package composecheck

import (
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
)

const root = "../../.."

func readFile(t *testing.T, name string) []byte {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(root, name))
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// The check of the repository's own compose file.
func TestComposeFileGivesEachServiceOnlyItsVariables(t *testing.T) {
	for _, problem := range Check(readFile(t, "docker-compose.yml")) {
		t.Error(problem)
	}
}

// Another file name would replace or extend docker-compose.yml unchecked. A
// local override file is the user's own, so it only counts in CI, where the
// checkout holds tracked files alone.
func TestNoOtherComposeFile(t *testing.T) {
	names := []string{"compose.yaml", "compose.yml", "docker-compose.yaml"}
	if os.Getenv("CI") != "" {
		names = append(names, "compose.override.yaml", "compose.override.yml",
			"docker-compose.override.yaml", "docker-compose.override.yml")
	}
	for _, name := range names {
		if _, err := os.Stat(filepath.Join(root, name)); err == nil {
			t.Errorf("%s exists and is not checked", name)
		}
	}
}

// A variable added to .env.example must be given to some service.
func TestEveryExampleVariableReachesAService(t *testing.T) {
	names := regexp.MustCompile(`(?m)^([A-Z_][A-Z0-9_]*)=`).FindAllStringSubmatch(string(readFile(t, ".env.example")), -1)
	if len(names) == 0 {
		t.Fatal("no variables found in .env.example")
	}
	for _, match := range names {
		found := slices.Contains(APIOnly, match[1])
		for _, variables := range Allowed {
			found = found || slices.Contains(variables, match[1])
		}
		for _, variables := range Mounts {
			found = found || slices.Contains(variables, match[1])
		}
		if !found {
			t.Errorf("%s is in .env.example but no service gets it", match[1])
		}
	}
}

// Proof that the check fails on bad compose files: each case spoils the repository's one.
func TestCheckRejectsBadComposeFiles(t *testing.T) {
	// Line endings depend on the checkout.
	good := strings.ReplaceAll(string(readFile(t, "docker-compose.yml")), "\r\n", "\n")
	if problems := Check([]byte(good)); len(problems) != 0 {
		t.Fatalf("the good file is rejected: %v", problems)
	}
	const gateway = "      WEBHOOK_SECRET: ${WEBHOOK_SECRET:-}\n"
	tests := []struct {
		name, old, new, want string
	}{
		{"GitHub token on the gateway", gateway, gateway + "      GITHUB_TOKEN: ${GITHUB_TOKEN:-}\n",
			"gateway: must not receive GITHUB_TOKEN"},
		{"blank dashboard token on the gateway", gateway, gateway + "      DASHBOARD_TOKEN: \"\"\n",
			"gateway: must not receive DASHBOARD_TOKEN"},
		{"model key under another name", gateway, "      WEBHOOK_SECRET: ${GEMINI_API_KEY}\n",
			"gateway: must not use ${GEMINI_API_KEY}"},
		{"secret inside a default", gateway, "      WEBHOOK_SECRET: ${WEBHOOK_SECRET:-$POSTGRES_PASSWORD}\n",
			"gateway: must not use ${POSTGRES_PASSWORD}"},
		{"secret in a command", "  gateway:\n", "  gateway:\n    command: [\"x\", \"${ANTHROPIC_API_KEY}\"]\n",
			"gateway: must not use ${ANTHROPIC_API_KEY}"},
		{"secret through an anchor", gateway, "      WEBHOOK_SECRET: *postgres-password\n",
			"gateway: must not use ${POSTGRES_PASSWORD}"},
		{"env_file", "  gateway:\n", "  gateway:\n    env_file: .env\n", "gateway: env_file is not allowed"},
		{"env_file through a merge", "  gateway:\n", "  gateway:\n    <<: {env_file: [.env]}\n",
			"gateway: env_file is not allowed"},
		{"extends", "  gateway:\n", "  gateway:\n    extends: {service: worker}\n", "gateway: extends is not allowed"},
		{"include", "services:\n", "include: [other.yml]\nservices:\n", "include is not allowed"},
		{"unknown service", "services:\n", "services:\n  debug:\n    image: alpine\n", "debug: unknown service"},
		{"variable lost", gateway, "", "gateway: WEBHOOK_SECRET is missing"},
		{"variable not passed through", gateway, "      WEBHOOK_SECRET: fixed\n",
			"gateway: WEBHOOK_SECRET must be set from ${WEBHOOK_SECRET}"},
		{"list form taking the shell's value", "  dashboard:\n", "  dashboard:\n    environment: [GITHUB_TOKEN]\n",
			"dashboard: environment must be a map"},
		// M2-GA-1: the GitHub App's variables and key.
		{"app ID on the gateway", gateway, gateway + "      GITHUB_APP_ID: ${GITHUB_APP_ID:-}\n",
			"gateway: must not receive GITHUB_APP_ID"},
		{"app ID on the api", "      DASHBOARD_TOKEN: ${DASHBOARD_TOKEN:-}\n",
			"      DASHBOARD_TOKEN: ${DASHBOARD_TOKEN:-}\n      GITHUB_APP_ID: ${GITHUB_APP_ID:-}\n",
			"api: must not receive GITHUB_APP_ID"},
		{"app ID lost from the worker", "      GITHUB_APP_ID: ${GITHUB_APP_ID:-}\n", "",
			"worker: GITHUB_APP_ID is missing"},
		{"key path as a worker variable", "      GITHUB_APP_ID: ${GITHUB_APP_ID:-}\n",
			"      GITHUB_APP_ID: ${GITHUB_APP_ID:-}\n      KEY: ${GITHUB_APP_PRIVATE_KEY_PATH:-}\n",
			"worker: must not use ${GITHUB_APP_PRIVATE_KEY_PATH}"},
		{"key path on the gateway", gateway, gateway + "      KEY: ${GITHUB_APP_PRIVATE_KEY_PATH:-}\n",
			"gateway: must not use ${GITHUB_APP_PRIVATE_KEY_PATH}"},
		{"key mounted into the gateway", "  gateway:\n", "  gateway:\n    volumes:\n      - ${GITHUB_APP_PRIVATE_KEY_PATH}:/key.pem:ro\n",
			"gateway: must not mount the GitHub App private key"},
		{"key file mounted into the api by path", "  api:\n", "  api:\n    volumes:\n      - /home/me/app.pem:/k:ro\n",
			"api: must not mount the GitHub App private key"},
		{"key mounted into the dashboard", "  dashboard:\n", "  dashboard:\n    volumes:\n      - ./secrets/github-app-key-placeholder.pem:/k:ro\n",
			"dashboard: must not mount the GitHub App private key"},
		{"key mount writable", "        read_only: true\n", "        read_only: false\n",
			"worker: the private key must be mounted read_only"},
		{"key mount at another path", "target: "+KeyTarget, "target: /app/key.pem",
			"worker: the private key must be mounted at"},
		{"key mount without a default", "${GITHUB_APP_PRIVATE_KEY_PATH:-./secrets/github-app-key-placeholder.pem}",
			"${GITHUB_APP_PRIVATE_KEY_PATH}", "worker: the private key mount's source must be"},
		{"key mount lost", "      - type: bind\n        source: ${GITHUB_APP_PRIVATE_KEY_PATH:-./secrets/github-app-key-placeholder.pem}\n        target: /run/secrets/github-app.pem\n        read_only: true\n        bind:\n          create_host_path: false\n",
			"      - redis-data:/tmp/not-the-key\n", "worker: the private key must be mounted exactly once"},
		{"key mount in the short syntax", "      - type: bind\n        source: ${GITHUB_APP_PRIVATE_KEY_PATH:-./secrets/github-app-key-placeholder.pem}\n        target: /run/secrets/github-app.pem\n        read_only: true\n        bind:\n          create_host_path: false\n",
			"      - ${GITHUB_APP_PRIVATE_KEY_PATH:-./secrets/github-app-key-placeholder.pem}:/run/secrets/github-app.pem:ro\n",
			"worker: the private key mount must use the long syntax"},
		{"dry run no longer the default", "${REVIEW_DRY_RUN:-true}", "${REVIEW_DRY_RUN:-false}",
			"worker: REVIEW_DRY_RUN must default to true"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			bad := strings.Replace(good, tt.old, tt.new, 1)
			if bad == good {
				t.Fatalf("%q is not in the good file", tt.old)
			}
			problems := strings.Join(Check([]byte(bad)), "\n")
			if !strings.Contains(problems, tt.want) {
				t.Errorf("problems %q do not mention %q", problems, tt.want)
			}
		})
	}
}

func TestCheckRejectsUnreadableFiles(t *testing.T) {
	for _, data := range []string{"", "services: [", "services: {}"} {
		if len(Check([]byte(data))) == 0 {
			t.Errorf("%q was accepted", data)
		}
	}
}

// The login variables belong to the api: no other service may have them, and
// the check refuses them on every one of the others.
func TestAPIOnlyVariablesAreRefusedOnEveryService(t *testing.T) {
	good := strings.ReplaceAll(string(readFile(t, "docker-compose.yml")), "\r\n", "\n")
	targets := map[string]string{
		"gateway":   "      WEBHOOK_SECRET: ${WEBHOOK_SECRET:-}\n",
		"worker":    "      GITHUB_APP_ID: ${GITHUB_APP_ID:-}\n",
		"postgres":  "      POSTGRES_USER: ${POSTGRES_USER:-reviewloop}\n",
		"redis":     "      REDISCLI_AUTH: *redis-password\n",
		"dashboard": "  dashboard:\n    build: ./dashboard\n",
	}
	for service, anchor := range targets {
		for _, variable := range APIOnly {
			t.Run(service+" "+variable, func(t *testing.T) {
				bad := strings.Replace(good, anchor, anchor+"      X_"+variable+": ${"+variable+":-}\n", 1)
				if service == "dashboard" {
					bad = strings.Replace(good, anchor, anchor+"    environment:\n      X: ${"+variable+":-}\n", 1)
				}
				if bad == good {
					t.Fatalf("%q is not in the good file", anchor)
				}
				problems := strings.Join(Check([]byte(bad)), "\n")
				if !strings.Contains(problems, service+": must not use ${"+variable+"}") {
					t.Errorf("problems %q do not mention %s", problems, variable)
				}
			})
		}
	}
}

// Even if Allowed is edited by mistake, the allow lists of the other services
// must not hold the API's variables or the key path as an environment variable.
func TestAllowListsKeepTheNewVariablesApart(t *testing.T) {
	for service, variables := range Allowed {
		for _, variable := range append([]string{KeyVariable}, APIOnly...) {
			if slices.Contains(variables, variable) && !(service == "api" && variable != KeyVariable) {
				t.Errorf("%s may not receive %s as an environment variable", service, variable)
			}
		}
	}
	for service, variables := range Mounts {
		if service != "worker" || !slices.Equal(variables, []string{KeyVariable}) {
			t.Errorf("Mounts[%s] = %v: only the worker mounts the key", service, variables)
		}
	}
	if !slices.Contains(Allowed["worker"], "GITHUB_APP_ID") {
		t.Error("the worker must get GITHUB_APP_ID")
	}
}

// The api gets all four login variables, each set from its own name, and loses
// the check's approval if one is dropped.
func TestAPIGetsTheLoginVariables(t *testing.T) {
	good := strings.ReplaceAll(string(readFile(t, "docker-compose.yml")), "\r\n", "\n")
	for _, variable := range APIOnly {
		if !slices.Contains(Allowed["api"], variable) {
			t.Errorf("the api must be allowed %s", variable)
		}
		line := "      " + variable + ": ${" + variable + ":-}\n"
		bad := strings.Replace(good, line, "", 1)
		if bad == good {
			t.Fatalf("%q is not in the compose file", line)
		}
		problems := strings.Join(Check([]byte(bad)), "\n")
		if !strings.Contains(problems, "api: "+variable+" is missing") {
			t.Errorf("dropping %s from the api was not noticed: %q", variable, problems)
		}
	}
}

// The default of the key mount: an empty file in the repository, so that an unset
// GITHUB_APP_PRIVATE_KEY_PATH still gives compose something to mount.
func TestKeyPlaceholderIsCommittedAndEmpty(t *testing.T) {
	data := readFile(t, "secrets/github-app-key-placeholder.pem")
	if len(data) != 0 {
		t.Errorf("the placeholder holds %d bytes: it must be empty, never a key", len(data))
	}
	if !strings.Contains(string(readFile(t, "docker-compose.yml")), "./secrets/github-app-key-placeholder.pem") {
		t.Error("docker-compose.yml does not default to the placeholder")
	}
}

// Each of the new variables is documented in .env.example with the service that
// reads it.
func TestNewVariablesNameTheirService(t *testing.T) {
	want := map[string]string{
		"GITHUB_APP_ID": "[worker]", "GITHUB_APP_PRIVATE_KEY_PATH": "[worker, mount]",
		"GITHUB_APP_CLIENT_ID": "[api]", "GITHUB_APP_CLIENT_SECRET": "[api]",
		"DASHBOARD_ALLOWED_LOGINS": "[api]", "SESSION_SECRET": "[api]",
		"OTEL_EXPORTER_OTLP_ENDPOINT": "[gateway, worker]",
	}
	lines := strings.Split(strings.ReplaceAll(string(readFile(t, ".env.example")), "\r\n", "\n"), "\n")
	for variable, tag := range want {
		found := false
		for i, line := range lines {
			if strings.HasPrefix(line, variable+"=") {
				found = true
				// The comment lines above, up to the first line that is not one.
				var comment string
				for j := i - 1; j >= 0 && strings.HasPrefix(lines[j], "#"); j-- {
					comment += lines[j] + "\n"
				}
				if !strings.Contains(comment, tag) {
					t.Errorf("the comment of %s does not say %s", variable, tag)
				}
				if strings.TrimPrefix(line, variable+"=") != "" {
					t.Errorf("%s must be empty in .env.example", variable)
				}
			}
		}
		if !found {
			t.Errorf("%s is not in .env.example", variable)
		}
	}
}
