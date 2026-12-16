package composecheck

import (
	"os"
	"path/filepath"
	"regexp"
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
		found := false
		for _, variables := range Allowed {
			for _, name := range variables {
				found = found || name == match[1]
			}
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
