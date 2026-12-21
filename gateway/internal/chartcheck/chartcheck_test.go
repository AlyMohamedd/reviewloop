package chartcheck

import (
	"os"
	"strings"
	"testing"

	"go.yaml.in/yaml/v3"
)

// testdata/rendered-default.yaml is "helm template" with the default values;
// scripts/check-chart.sh keeps it current and fails when it is stale.
func load(t *testing.T) []Doc {
	t.Helper()
	data, err := os.ReadFile("testdata/rendered-default.yaml")
	if err != nil {
		t.Fatal(err)
	}
	docs, err := Parse(data)
	if err != nil {
		t.Fatal(err)
	}
	return docs
}

func find(docs []Doc, kind, n string) Doc {
	for _, d := range docs {
		if d["kind"] == kind && name(d) == n {
			return d
		}
	}
	panic("not found " + kind + " " + n)
}

func container(d Doc) map[string]any {
	return list(get(d, "spec", "template", "spec", "containers"))[0].(map[string]any)
}

func envOf(c map[string]any) []any { return list(c["env"]) }

func removeEnv(c map[string]any, n string) {
	var out []any
	for _, e := range envOf(c) {
		if e.(map[string]any)["name"] != n {
			out = append(out, e)
		}
	}
	c["env"] = out
}

func TestRenderedDefaultPasses(t *testing.T) {
	if p := Check(load(t), true); len(p) != 0 {
		t.Fatalf("default chart has problems: %v", p)
	}
}

// RENDERED_CHART names a file rendered with other values (production-like).
func TestRenderedFromEnvironment(t *testing.T) {
	path := os.Getenv("RENDERED_CHART")
	if path == "" {
		t.Skip("RENDERED_CHART not set")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	docs, err := Parse(data)
	if err != nil {
		t.Fatal(err)
	}
	if p := Check(docs, os.Getenv("RENDERED_DEFAULTS") != "no"); len(p) != 0 {
		t.Fatalf("problems: %v", p)
	}
}

func TestBadCharts(t *testing.T) {
	cases := []struct {
		name   string
		mutate func(docs []Doc)
		want   string
	}{
		{"extra variable on the gateway", func(d []Doc) {
			c := container(find(d, "Deployment", "gateway"))
			c["env"] = append(envOf(c), map[string]any{"name": "GEMINI_API_KEY", "value": "x"})
		}, "gateway: must not receive GEMINI_API_KEY"},
		{"login secret on the worker", func(d []Doc) {
			c := container(find(d, "Deployment", "worker"))
			c["env"] = append(envOf(c), map[string]any{"name": "SESSION_SECRET", "value": "x"})
		}, "worker: must not receive SESSION_SECRET"},
		{"missing variable", func(d []Doc) {
			removeEnv(container(find(d, "Deployment", "api")), "SESSION_SECRET")
		}, "api: is missing SESSION_SECRET"},
		{"secret as a literal value", func(d []Doc) {
			c := container(find(d, "Deployment", "gateway"))
			removeEnv(c, "WEBHOOK_SECRET")
			c["env"] = append(envOf(c), map[string]any{"name": "WEBHOOK_SECRET", "value": "hunter2"})
		}, "WEBHOOK_SECRET must come from a Secret"},
		{"envFrom", func(d []Doc) {
			container(find(d, "Deployment", "gateway"))["envFrom"] = []any{map[string]any{"secretRef": map[string]any{"name": "s"}}}
		}, "gateway: envFrom is not allowed"},
		{"dry run off by default", func(d []Doc) {
			for _, e := range envOf(container(find(d, "Deployment", "worker"))) {
				if m := e.(map[string]any); m["name"] == "REVIEW_DRY_RUN" {
					m["value"] = "false"
				}
			}
		}, "REVIEW_DRY_RUN must default"},
		{"no limits", func(d []Doc) {
			delete(container(find(d, "Deployment", "api"))["resources"].(map[string]any), "limits")
		}, "api/api: resources.limits.cpu is missing"},
		{"no readiness probe", func(d []Doc) {
			delete(container(find(d, "Deployment", "gateway")), "readinessProbe")
		}, "gateway/gateway: readinessProbe is missing"},
		{"escalation allowed", func(d []Doc) {
			container(find(d, "Deployment", "gateway"))["securityContext"].(map[string]any)["allowPrivilegeEscalation"] = true
		}, "allowPrivilegeEscalation must be false"},
		{"load balancer", func(d []Doc) {
			find(d, "Service", "dashboard")["spec"].(map[string]any)["type"] = "LoadBalancer"
		}, "only ClusterIP is allowed"},
		{"host port", func(d []Doc) {
			container(find(d, "Deployment", "gateway"))["ports"].([]any)[0].(map[string]any)["hostPort"] = 80
		}, "hostPort is not allowed"},
		{"chart creates a secret", func(d []Doc) {
			*(&d[0]) = Doc{"kind": "Secret", "metadata": map[string]any{"name": "x"}}
		}, "must not create Secrets"},
		{"dashboard published", func(d []Doc) {
			for _, doc := range d {
				if doc["kind"] == "Ingress" {
					doc["spec"].(map[string]any)["rules"].([]any)[0].(map[string]any)["http"].(map[string]any)["paths"].([]any)[0].(map[string]any)["backend"].(map[string]any)["service"].(map[string]any)["name"] = "dashboard"
				}
			}
		}, "only the gateway's /webhooks/github"},
		{"gateway container lost its metrics port", func(d []Doc) {
			container(find(d, "Deployment", "gateway"))["ports"] = container(find(d, "Deployment", "gateway"))["ports"].([]any)[:1]
		}, "gateway: no container port named metrics"},
		{"metrics port number wrong", func(d []Doc) {
			container(find(d, "Deployment", "worker"))["ports"].([]any)[0].(map[string]any)["containerPort"] = 9999
		}, "worker: metrics containerPort is 9999"},
		{"worker service lost its metrics port", func(d []Doc) {
			find(d, "Service", "worker")["spec"].(map[string]any)["ports"] = []any{}
		}, "service worker: no port named metrics"},
		{"service monitor with no selector", func(d []Doc) {
			monitor(d, "gateway")["spec"].(map[string]any)["selector"] = map[string]any{"matchLabels": map[string]any{}}
		}, "selector is empty"},
		{"service monitor selecting nothing", func(d []Doc) {
			monitor(d, "gateway")["spec"].(map[string]any)["selector"].(map[string]any)["matchLabels"] = map[string]any{"app.kubernetes.io/name": "nothing"}
		}, "selector matches 0 services"},
		{"service monitor naming a wrong port", func(d []Doc) {
			monitor(d, "worker")["spec"].(map[string]any)["endpoints"].([]any)[0].(map[string]any)["port"] = "http"
		}, `port "http" is not a port of service worker`},
		{"key mounted outside the worker", func(d []Doc) {
			c := container(find(d, "Deployment", "api"))
			c["volumeMounts"] = append(list(c["volumeMounts"]), map[string]any{"mountPath": "/run/secrets/github-app.pem"})
		}, "the key file is for the worker"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// A deep copy through YAML, so cases do not affect each other.
			var docs []Doc
			data, _ := yaml.Marshal(load(t))
			if err := yaml.Unmarshal(data, &docs); err != nil {
				t.Fatal(err)
			}
			if strings.Contains(tc.name, "service monitor") {
				docs = append(docs, serviceMonitor("gateway"), serviceMonitor("worker"))
			}
			if tc.name == "chart creates a secret" {
				docs = append([]Doc{{}}, docs...)
			}
			tc.mutate(docs)
			problems := strings.Join(Check(docs, true), "\n")
			if !strings.Contains(problems, tc.want) {
				t.Fatalf("expected %q in:\n%s", tc.want, problems)
			}
		})
	}
}

// serviceMonitor is what the chart renders for one service with
// metrics.serviceMonitor.enabled (templates/servicemonitor.yaml).
func serviceMonitor(service string) Doc {
	return Doc{"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor",
		"metadata": map[string]any{"name": service},
		"spec": map[string]any{
			"selector":  map[string]any{"matchLabels": map[string]any{"app.kubernetes.io/name": service}},
			"endpoints": []any{map[string]any{"port": "metrics", "path": "/metrics"}},
		}}
}

func monitor(docs []Doc, service string) Doc { return find(docs, "ServiceMonitor", service) }

func TestServiceMonitorsOfTheChartPass(t *testing.T) {
	docs := append(load(t), serviceMonitor("gateway"), serviceMonitor("worker"))
	if p := Check(docs, true); len(p) != 0 {
		t.Fatalf("problems: %v", p)
	}
}
