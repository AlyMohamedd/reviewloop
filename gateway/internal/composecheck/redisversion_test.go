package composecheck

import (
	"regexp"
	"strings"
	"testing"
)

// M4-01: one Redis image tag everywhere it is run, so what the tests, CI and
// the chart start is what Compose runs. Historical notes under docs/ are not
// listed on purpose: they describe what was true when they were written.
var redisTag = regexp.MustCompile(`\bredis:(\d+(?:\.\d+)*-[a-z]+)`)

var redisFiles = []string{
	"deploy/helm/reviewloop/values.yaml",
	".github/workflows/ci.yml",
	"gateway/queue_test.go",
	"gateway/redis_test.go",
	"gateway/redisauth_test.go",
	"worker/tests/conftest.py",
	"worker/tests/test_redis_auth.py",
	"README.md",
	"worker/README.md",
}

func TestRedisImageTagIsTheSameEverywhere(t *testing.T) {
	compose := redisTag.FindStringSubmatch(string(readFile(t, "docker-compose.yml")))
	if compose == nil {
		t.Fatal("no redis image in docker-compose.yml")
	}
	want := compose[1]
	for _, name := range redisFiles {
		found := redisTag.FindAllStringSubmatch(string(readFile(t, name)), -1)
		if len(found) == 0 && !strings.HasSuffix(name, "README.md") {
			t.Errorf("%s names no redis image; the check would pass for the wrong reason", name)
		}
		for _, match := range found {
			if match[1] != want {
				t.Errorf("%s uses redis:%s but docker-compose.yml uses redis:%s", name, match[1], want)
			}
		}
	}
}
