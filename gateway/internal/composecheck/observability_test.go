package composecheck

import (
	"encoding/json"
	"regexp"
	"strings"
	"testing"

	"go.yaml.in/yaml/v3"
)

// M4-05: the local observability stack. These checks read the committed files
// only; nothing is started.

var observabilityServices = []string{"prometheus", "otel-collector", "tempo", "grafana"}

func composeServices(t *testing.T) map[string]map[string]any {
	t.Helper()
	var file struct {
		Services map[string]map[string]any `yaml:"services"`
	}
	if err := yaml.Unmarshal(readFile(t, "docker-compose.yml"), &file); err != nil {
		t.Fatal(err)
	}
	return file.Services
}

func TestObservabilityServicesAreOptionalPinnedAndLocal(t *testing.T) {
	services := composeServices(t)
	pinned := regexp.MustCompile(`:v?\d+(\.\d+)+$`)
	for _, name := range observabilityServices {
		service, ok := services[name]
		if !ok {
			t.Errorf("%s is not in docker-compose.yml", name)
			continue
		}
		profiles, _ := service["profiles"].([]any)
		if len(profiles) != 1 || profiles[0] != "observability" {
			t.Errorf("%s: profiles = %v, want [observability] so a plain \"up\" does not start it", name, profiles)
		}
		image, _ := service["image"].(string)
		if !pinned.MatchString(image) {
			t.Errorf("%s: image %q must be pinned to a version tag", name, image)
		}
		for _, banned := range []string{"privileged", "network_mode", "pid", "cap_add", "devices"} {
			if _, found := service[banned]; found {
				t.Errorf("%s: %s is not allowed", name, banned)
			}
		}
		ports, _ := service["ports"].([]any)
		if name != "prometheus" && name != "grafana" && len(ports) != 0 {
			t.Errorf("%s publishes ports %v; only Prometheus and Grafana may", name, ports)
		}
		for _, port := range ports {
			if !strings.HasPrefix(port.(string), "127.0.0.1:") {
				t.Errorf("%s: port %v is not bound to 127.0.0.1", name, port)
			}
		}
		for _, volume := range service["volumes"].([]any) {
			text, _ := volume.(string)
			if strings.HasPrefix(text, "./") && !strings.HasSuffix(text, ":ro") {
				t.Errorf("%s: config mount %q must be read-only", name, text)
			}
		}
	}
}

// Metrics ports of the gateway and worker are never published to the host.
func TestMetricsPortsAreNotPublished(t *testing.T) {
	for name, service := range composeServices(t) {
		ports, _ := service["ports"].([]any)
		for _, port := range ports {
			if strings.Contains(port.(string), "9100") || strings.Contains(port.(string), "9101") {
				t.Errorf("%s publishes a metrics port: %v", name, port)
			}
		}
	}
}

func TestGrafanaRefusesAnEmptyOrExamplePassword(t *testing.T) {
	text := string(readFile(t, "docker-compose.yml"))
	if !strings.Contains(text, `""|change-me*)`) || !strings.Contains(text, "exec /run.sh") {
		t.Error("grafana must refuse an empty or change-me password before it starts")
	}
	if !regexp.MustCompile(`(?m)^GRAFANA_ADMIN_PASSWORD=change-me`).Match(readFile(t, ".env.example")) {
		t.Error(".env.example must hold a change-me placeholder for GRAFANA_ADMIN_PASSWORD, never a real value")
	}
}

// What the gateway and worker define, so the dashboard and rules can be checked
// against it. Prometheus adds suffixes to counters and histograms.
func definedMetrics(t *testing.T) map[string]bool {
	t.Helper()
	known := map[string]bool{"up": true}
	for _, source := range []string{"gateway/metrics.go", "worker/metrics.py"} {
		for _, match := range regexp.MustCompile(`"(reviewloop_[a-z_]+)"`).FindAllStringSubmatch(string(readFile(t, source)), -1) {
			for _, suffix := range []string{"", "_total", "_bucket", "_count", "_sum"} {
				known[strings.TrimSuffix(match[1], "_total")+suffix] = true
				known[match[1]+suffix] = true
			}
		}
	}
	return known
}

var metricName = regexp.MustCompile(`\b(reviewloop_[a-z_]+|up)\b`)

func checkExpression(t *testing.T, where, expr string, known map[string]bool) {
	t.Helper()
	// Label values such as result="..." are not metric names.
	withoutLabels := regexp.MustCompile(`"[^"]*"`).ReplaceAllString(expr, `""`)
	found := metricName.FindAllString(withoutLabels, -1)
	if len(found) == 0 {
		t.Errorf("%s: no metric in %q", where, expr)
	}
	for _, name := range found {
		if !known[name] {
			t.Errorf("%s: %q uses %s, which neither the gateway nor the worker defines", where, expr, name)
		}
	}
}

func TestDashboardQueriesUseExistingMetrics(t *testing.T) {
	var dashboard struct {
		Panels []struct {
			Title   string `json:"title"`
			Targets []struct {
				Expr string `json:"expr"`
			} `json:"targets"`
		} `json:"panels"`
	}
	if err := json.Unmarshal(readFile(t, "observability/grafana/dashboards/reviewloop.json"), &dashboard); err != nil {
		t.Fatal(err)
	}
	if len(dashboard.Panels) < 10 {
		t.Fatalf("only %d panels", len(dashboard.Panels))
	}
	known := definedMetrics(t)
	for _, panel := range dashboard.Panels {
		if len(panel.Targets) == 0 {
			t.Errorf("panel %q has no query", panel.Title)
		}
		for _, target := range panel.Targets {
			checkExpression(t, "panel "+panel.Title, target.Expr, known)
		}
	}
}

func TestAlertRulesUseExistingMetricsAndAreDescribed(t *testing.T) {
	var file struct {
		Groups []struct {
			Rules []struct {
				Alert       string            `yaml:"alert"`
				Expr        string            `yaml:"expr"`
				Annotations map[string]string `yaml:"annotations"`
				Labels      map[string]string `yaml:"labels"`
			} `yaml:"rules"`
		} `yaml:"groups"`
	}
	if err := yaml.Unmarshal(readFile(t, "observability/prometheus/alerts.yml"), &file); err != nil {
		t.Fatal(err)
	}
	known, seen := definedMetrics(t), map[string]bool{}
	for _, group := range file.Groups {
		for _, rule := range group.Rules {
			if seen[rule.Alert] {
				t.Errorf("alert %s is defined twice", rule.Alert)
			}
			seen[rule.Alert] = true
			checkExpression(t, "alert "+rule.Alert, rule.Expr, known)
			if rule.Annotations["summary"] == "" || rule.Labels["severity"] == "" {
				t.Errorf("alert %s needs a summary and a severity", rule.Alert)
			}
		}
	}
	for _, want := range []string{"ReviewQueueEntryTooOld", "ReviewJobDeadLettered", "GatewayRefusingWebhooks", "ReviewLoopTargetDown"} {
		if !seen[want] {
			t.Errorf("alert %s is missing", want)
		}
	}
}

// The scrape targets are the ports the services listen on by default.
func TestPrometheusScrapesTheDefaultMetricsPorts(t *testing.T) {
	var file struct {
		ScrapeConfigs []struct {
			Job string `yaml:"job_name"`
			DNS []struct {
				Names []string `yaml:"names"`
				Port  int      `yaml:"port"`
			} `yaml:"dns_sd_configs"`
		} `yaml:"scrape_configs"`
	}
	if err := yaml.Unmarshal(readFile(t, "observability/prometheus/prometheus.yml"), &file); err != nil {
		t.Fatal(err)
	}
	want := map[string]struct {
		service string
		port    int
		source  string
		pattern string
	}{
		"gateway": {"gateway", 9100, "gateway/metrics.go", `defaultMetricsAddr = ":9100"`},
		"worker":  {"worker", 9101, "worker/metrics.py", `DEFAULT_PORT = 9101`},
	}
	for _, job := range file.ScrapeConfigs {
		expected, ok := want[job.Job]
		if !ok {
			continue
		}
		delete(want, job.Job)
		if len(job.DNS) != 1 || job.DNS[0].Port != expected.port || job.DNS[0].Names[0] != expected.service {
			t.Errorf("job %s: %+v", job.Job, job.DNS)
		}
		if !strings.Contains(string(readFile(t, expected.source)), expected.pattern) {
			t.Errorf("%s no longer has %s", expected.source, expected.pattern)
		}
	}
	for job := range want {
		t.Errorf("no scrape job %s", job)
	}
}
