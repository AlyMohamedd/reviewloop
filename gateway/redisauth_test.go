package main

import (
	"context"
	"net/http"
	"net/url"
	"strings"
	"testing"

	"github.com/testcontainers/testcontainers-go"
	tcredis "github.com/testcontainers/testcontainers-go/modules/redis"
)

// Every kind of character that would need escaping inside a URL, a shell or a
// Redis configuration file.
const testRedisPassword = `p@ss word:/?#[]%$'"\ end`

func TestRedisPasswordPrecedence(t *testing.T) {
	tests := []struct {
		name         string
		url          string
		password     string
		wantUser     string
		wantPassword string
	}{
		{"no password anywhere", "redis://redis:6379/0", "", "", ""},
		{"from REDIS_PASSWORD, used as is", "redis://redis:6379/0", testRedisPassword, "", testRedisPassword},
		{"from the URL, decoded", "redis://:pa%40ss@redis:6379/0", "", "", "pa@ss"},
		{"the URL wins", "redis://:from-url@redis:6379/0", "from-variable", "", "from-url"},
		{"user in the URL, password from the variable", "redis://reviewer@redis:6379/0", "from-variable", "reviewer", "from-variable"},
		{"empty password in the URL", "redis://:@redis:6379/0", "from-variable", "", "from-variable"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			client, err := newRedisClient(tt.url, tt.password)
			if err != nil {
				t.Fatalf("new redis client: %v", err)
			}
			defer client.Close()
			opts := client.Options()
			if opts.Username != tt.wantUser || opts.Password != tt.wantPassword {
				t.Errorf("user, password = %q, %q, want %q, %q",
					opts.Username, opts.Password, tt.wantUser, tt.wantPassword)
			}
		})
	}
}

func TestRedisClientFromEnvironment(t *testing.T) {
	t.Setenv("REDIS_URL", "redis://redis:6379/0")
	t.Setenv("REDIS_PASSWORD", testRedisPassword)
	client, err := redisClientFromEnv()
	if err != nil {
		t.Fatalf("redis client: %v", err)
	}
	defer client.Close()
	if got := client.Options().Password; got != testRedisPassword {
		t.Errorf("password = %q, want REDIS_PASSWORD", got)
	}
}

func TestPasswordProtectedRedis(t *testing.T) {
	ctx := context.Background()
	container, err := tcredis.Run(ctx, "redis:7-alpine",
		testcontainers.WithCmdArgs("--requirepass", testRedisPassword))
	testcontainers.CleanupContainer(t, container)
	if err != nil {
		t.Fatalf("start redis: %v", err)
	}
	plain, err := container.ConnectionString(ctx)
	if err != nil {
		t.Fatalf("connection string: %v", err)
	}
	withPassword, err := url.Parse(plain)
	if err != nil {
		t.Fatalf("parse url: %v", err)
	}
	withPassword.User = url.UserPassword("", testRedisPassword)

	const wrong = "wrong-redis-password"
	tests := []struct {
		name     string
		url      string
		password string
		accepted bool
	}{
		{"password from REDIS_PASSWORD", plain, testRedisPassword, true},
		{"password in the URL", withPassword.String(), "", true},
		{"password in the URL wins", withPassword.String(), wrong, true},
		{"no password", plain, "", false},
		{"wrong password", plain, wrong, false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			logs := captureLogs(t)
			client, err := newRedisClient(tt.url, tt.password)
			if err != nil {
				t.Fatalf("new redis client: %v", err)
			}
			defer client.Close()
			handler := newHandler(redisPinger{client}, redisQueue{client}, []byte(testSecret))

			wantReady, wantQueued := http.StatusOK, http.StatusAccepted
			if !tt.accepted {
				wantReady, wantQueued = http.StatusServiceUnavailable, http.StatusServiceUnavailable
			}
			if got := readyz(t, handler); got != wantReady {
				t.Errorf("readyz = %d, want %d", got, wantReady)
			}
			// A new delivery ID per case, so an accepted one is not a duplicate.
			code, body := serve(handler, pullRequestRequest(tt.name, fixture(t, "pull_request.opened")))
			if code != wantQueued {
				t.Errorf("webhook = %d %s, want %d", code, body, wantQueued)
			}

			output := logs.String() + body
			if err := client.Ping(ctx).Err(); err != nil {
				output += err.Error()
			}
			for _, secret := range []string{wrong, "p@ss word"} {
				if strings.Contains(output, secret) {
					t.Errorf("logs, error or response leak a password: %s", output)
				}
			}
		})
	}
}
