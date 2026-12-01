package main

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/testcontainers/testcontainers-go"
	tcredis "github.com/testcontainers/testcontainers-go/modules/redis"
)

func readyz(t *testing.T, handler http.Handler) int {
	t.Helper()
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("GET", "/readyz", nil))
	return rec.Code
}

func TestReadyzWithRealRedis(t *testing.T) {
	ctx := context.Background()
	container, err := tcredis.Run(ctx, "redis:7-alpine")
	testcontainers.CleanupContainer(t, container)
	if err != nil {
		t.Fatalf("start redis: %v", err)
	}
	url, err := container.ConnectionString(ctx)
	if err != nil {
		t.Fatalf("connection string: %v", err)
	}
	client, err := newRedisClient(url, "")
	if err != nil {
		t.Fatalf("new redis client: %v", err)
	}
	defer client.Close()
	handler := newHandler(redisPinger{client}, redisQueue{client}, nil)

	if got := readyz(t, handler); got != http.StatusOK {
		t.Fatalf("with redis running: status = %d, want 200", got)
	}

	if err := container.Stop(ctx, nil); err != nil {
		t.Fatalf("stop redis: %v", err)
	}
	if got := readyz(t, handler); got != http.StatusServiceUnavailable {
		t.Fatalf("with redis stopped: status = %d, want 503", got)
	}
}

// A Redis that accepts connections but never replies must not hang readiness.
func TestReadyzTimesOutOnUnresponsiveRedis(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	// Connections complete in the kernel backlog and are never answered.
	defer listener.Close()

	client, err := newRedisClient("redis://"+listener.Addr().String(), "")
	if err != nil {
		t.Fatalf("new redis client: %v", err)
	}
	defer client.Close()

	start := time.Now()
	if got := readyz(t, newHandler(redisPinger{client}, redisQueue{client}, nil)); got != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", got)
	}
	if elapsed := time.Since(start); elapsed > readyTimeout+500*time.Millisecond {
		t.Errorf("readyz took %s, want about %s", elapsed, readyTimeout)
	}
}

func TestNewRedisClientRejectsBadURL(t *testing.T) {
	tests := []struct {
		name string
		url  string
	}{
		{"empty", ""},
		{"wrong scheme", "http://:s3cret@redis:6379"},
		{"unparseable", "redis://:s3cret@redis:not-a-port"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, err := newRedisClient(tt.url, "s3cret")
			if err == nil {
				t.Fatal("expected an error")
			}
			if strings.Contains(err.Error(), "s3cret") {
				t.Errorf("error leaks the password: %v", err)
			}
		})
	}
}
