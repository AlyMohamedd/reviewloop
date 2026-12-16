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
	"gateway": {"WEBHOOK_SECRET", "REDIS_URL", "REDIS_PASSWORD"},
	"worker": append([]string{"REDIS_URL", "REDIS_PASSWORD", "GITHUB_TOKEN", "REVIEW_PROVIDER",
		"ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GEMINI_MODEL", "REVIEW_DRY_RUN"}, database...),
	"api":       append([]string{"DASHBOARD_TOKEN"}, database...),
	"dashboard": {},
}

// The name a variable has inside the container, where it differs.
var renamed = map[string]map[string]string{"redis": {"REDIS_PASSWORD": "REDISCLI_AUTH"}}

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
		for _, used := range references(service) {
			if !slices.Contains(allowed, used) {
				report("%s: must not use ${%s}", name, used)
			}
		}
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
