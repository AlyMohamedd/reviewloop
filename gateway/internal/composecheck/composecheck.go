// Package composecheck checks which environment variables docker-compose.yml
// gives to each service. It reads the file as it is written: nothing is
// interpolated, so no value from .env or the shell is ever seen.
package composecheck

import (
	"fmt"
	"regexp"
	"slices"
	"strings"

	"go.yaml.in/yaml/v3"
)

var database = []string{"POSTGRES_PASSWORD", "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_DB"}

// Allowed lists, for every service, the variables it gets: no more and no less.
// Change it only together with the code that reads the variable.
var Allowed = map[string][]string{
	"redis":    {"REDIS_PASSWORD"}, // as REDISCLI_AUTH
	"postgres": {"POSTGRES_PASSWORD", "POSTGRES_USER", "POSTGRES_DB"},
	// Faces the internet.
	"gateway": {"WEBHOOK_SECRET", "REDIS_URL", "REDIS_PASSWORD", "OTEL_EXPORTER_OTLP_ENDPOINT"},
	"worker": append([]string{"REDIS_URL", "REDIS_PASSWORD", "GITHUB_TOKEN", "REVIEW_PROVIDER",
		"ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GEMINI_MODEL", "REVIEW_DRY_RUN",
		"GITHUB_APP_ID", "OTEL_EXPORTER_OTLP_ENDPOINT"}, database...),
	"api": append([]string{"DASHBOARD_TOKEN", "GITHUB_APP_CLIENT_ID", "GITHUB_APP_CLIENT_SECRET",
		"DASHBOARD_ALLOWED_LOGINS", "SESSION_SECRET"}, database...),
	"dashboard": {},
	// The observability profile (M4-05): only Grafana has a secret, its admin password.
	"prometheus":     {},
	"otel-collector": {},
	"tempo":          {},
	"grafana":        {"GRAFANA_ADMIN_PASSWORD"},
}

// Optional lists the Compose services that exist only under the "observability"
// profile (M4-05). They are not part of the application and are deliberately not
// in the Helm chart: a cluster brings its own monitoring stack.
var Optional = []string{"prometheus", "otel-collector", "tempo", "grafana"}

// Mounts lists, for a service, the variables that may appear in its volumes and
// nowhere else: not in its environment. GITHUB_APP_PRIVATE_KEY_PATH names the
// host file of the GitHub App's private key, which only the worker mounts.
var Mounts = map[string][]string{
	"worker": {"GITHUB_APP_PRIVATE_KEY_PATH"},
}

// APIOnly lists variables that belong to the API service alone (GitHub login of
// the dashboard, M2-GA-2). Allowed["api"] holds them; whatever Allowed says, no
// other service may use them.
var APIOnly = []string{"GITHUB_APP_CLIENT_ID", "GITHUB_APP_CLIENT_SECRET", "SESSION_SECRET",
	"DASHBOARD_ALLOWED_LOGINS"}

// The key mount of the worker: where the file is inside the container.
const (
	KeyVariable = "GITHUB_APP_PRIVATE_KEY_PATH"
	KeyTarget   = "/run/secrets/github-app.pem"
	keySource   = "${" + KeyVariable + ":-"
)

// The name a variable has inside the container, where it differs.
var renamed = map[string]map[string]string{"redis": {"REDIS_PASSWORD": "REDISCLI_AUTH"},
	"grafana": {"GRAFANA_ADMIN_PASSWORD": "GF_SECURITY_ADMIN_PASSWORD"}}

var reference = regexp.MustCompile(`\$\{?([A-Za-z_][A-Za-z0-9_]*)`)

// Check returns what is wrong with a compose file; nothing means it passes.
func Check(data []byte) []string {
	var file map[string]any
	if err := yaml.Unmarshal(data, &file); err != nil {
		return []string{"cannot parse the compose file: " + err.Error()}
	}
	var problems []string
	report := func(format string, args ...any) {
		problems = append(problems, fmt.Sprintf(format, args...))
	}
	if _, ok := file["include"]; ok {
		report("include is not allowed")
	}
	services, _ := file["services"].(map[string]any)
	if len(services) == 0 {
		report("no services found")
	}
	for name, node := range services {
		allowed, known := Allowed[name]
		service, ok := node.(map[string]any)
		if !known || !ok {
			report("%s: unknown service, add it to composecheck.Allowed", name)
			continue
		}
		// Other ways for variables or files of them to get in.
		for _, key := range []string{"env_file", "extends", "secrets", "configs", "volumes_from"} {
			if _, ok := service[key]; ok {
				report("%s: %s is not allowed", name, key)
			}
		}
		// Variables used by volumes may include those of Mounts; elsewhere not.
		withoutVolumes := map[string]any{}
		for key, value := range service {
			if key != "volumes" {
				withoutVolumes[key] = value
			}
		}
		for _, used := range references(withoutVolumes) {
			if !slices.Contains(allowed, used) {
				report("%s: must not use ${%s}", name, used)
			}
		}
		for _, used := range references(service["volumes"]) {
			if !slices.Contains(allowed, used) && !slices.Contains(Mounts[name], used) {
				report("%s: must not use ${%s}", name, used)
			}
		}
		for _, used := range references(service) {
			if name != "api" && slices.Contains(APIOnly, used) {
				report("%s: must not use ${%s}, which only the api may have", name, used)
			}
		}
		checkKeyMount(name, service, report)
		environment, ok := service["environment"].(map[string]any)
		if !ok && service["environment"] != nil {
			report("%s: environment must be a map of NAME: value", name)
			continue
		}
		expected := map[string]string{} // container name -> .env name
		for _, variable := range allowed {
			inside := variable
			if other, ok := renamed[name][variable]; ok {
				inside = other
			}
			expected[inside] = variable
		}
		for inside := range environment {
			if _, ok := expected[inside]; !ok {
				report("%s: must not receive %s", name, inside)
			}
		}
		for inside, variable := range expected {
			value, ok := environment[inside]
			if !ok {
				report("%s: %s is missing", name, inside)
				continue
			}
			text, _ := value.(string)
			if !slices.Contains(references(text), variable) {
				report("%s: %s must be set from ${%s}", name, inside, variable)
			}
			if variable == "REVIEW_DRY_RUN" && text != "${REVIEW_DRY_RUN:-true}" {
				report("%s: REVIEW_DRY_RUN must default to true", name)
			}
		}
	}
	slices.Sort(problems)
	return problems
}

// references lists the variables that Compose would interpolate anywhere in
// node. "$$" is a literal dollar.
func references(node any) []string {
	var found []string
	switch value := node.(type) {
	case string:
		for _, match := range reference.FindAllStringSubmatch(strings.ReplaceAll(value, "$$", ""), -1) {
			found = append(found, match[1])
		}
	case []any:
		for _, item := range value {
			found = append(found, references(item)...)
		}
	case map[string]any:
		for key, item := range value {
			found = append(found, references(key)...)
			found = append(found, references(item)...)
		}
	}
	return found
}

// checkKeyMount makes sure the private key is mounted by the worker alone, once,
// read-only, at KeyTarget, from a host path that has a default (so that an unset
// variable still works), and that no other service mounts a key file.
func checkKeyMount(name string, service map[string]any, report func(string, ...any)) {
	volumes, _ := service["volumes"].([]any)
	mounts := 0
	for _, volume := range volumes {
		text := fmt.Sprint(volume)
		if !strings.Contains(text, KeyVariable) && !strings.Contains(text, KeyTarget) &&
			!strings.Contains(text, ".pem") && !strings.Contains(text, "github-app") {
			continue
		}
		if name != "worker" {
			report("%s: must not mount the GitHub App private key", name)
			continue
		}
		mount, ok := volume.(map[string]any)
		if !ok {
			report("worker: the private key mount must use the long syntax (type, source, target, read_only)")
			continue
		}
		mounts++
		if mount["type"] != "bind" {
			report("worker: the private key mount must be of type bind")
		}
		if source, _ := mount["source"].(string); !strings.HasPrefix(source, keySource) {
			report("worker: the private key mount's source must be ${%s:-<committed placeholder>}", KeyVariable)
		}
		if mount["target"] != KeyTarget {
			report("worker: the private key must be mounted at %s", KeyTarget)
		}
		if mount["read_only"] != true {
			report("worker: the private key must be mounted read_only")
		}
	}
	if name == "worker" && mounts != 1 {
		report("worker: the private key must be mounted exactly once, at %s", KeyTarget)
	}
}
