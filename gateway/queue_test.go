package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
	"github.com/testcontainers/testcontainers-go"
	tcredis "github.com/testcontainers/testcontainers-go/modules/redis"
)

const (
	queuedBody      = `{"status":"queued"}`
	duplicateBody   = `{"status":"duplicate"}`
	unavailableBody = `{"status":"unavailable"}`
)

// fakeQueue records what the handler asks to enqueue.
type fakeQueue struct {
	duplicate bool
	err       error

	jobs        []job
	hasDeadline bool
}

func (f *fakeQueue) Enqueue(ctx context.Context, j job) (bool, error) {
	f.jobs = append(f.jobs, j)
	_, f.hasDeadline = ctx.Deadline()
	return !f.duplicate && f.err == nil, f.err
}

// pullRequestRequest builds a correctly signed pull_request webhook.
func pullRequestRequest(delivery, body string) *http.Request {
	req := httptest.NewRequest("POST", "/webhooks/github", strings.NewReader(body))
	req.Header.Set("X-GitHub-Event", "pull_request")
	req.Header.Set("X-GitHub-Delivery", delivery)
	req.Header.Set("X-Hub-Signature-256", sign(testSecret, body))
	return req
}

func serve(handler http.Handler, req *http.Request) (int, string) {
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	return rec.Code, strings.TrimSpace(rec.Body.String())
}

func TestWebhookEnqueueOutcomes(t *testing.T) {
	tests := []struct {
		name     string
		queue    fakeQueue
		wantCode int
		wantBody string
		wantLog  string
	}{
		{"queued", fakeQueue{}, http.StatusAccepted, queuedBody, "job queued"},
		{"duplicate", fakeQueue{duplicate: true}, http.StatusOK, duplicateBody, "duplicate delivery"},
		{"redis error", fakeQueue{err: errors.New("connection refused")},
			http.StatusServiceUnavailable, unavailableBody, "enqueue failed"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			logs := captureLogs(t)
			queue := tt.queue
			handler := newHandler(fakePinger{}, &queue, []byte(testSecret))
			code, body := serve(handler, pullRequestRequest("delivery-123", fixture(t, "pull_request.opened")))

			if code != tt.wantCode || body != tt.wantBody {
				t.Errorf("response = %d %s, want %d %s", code, body, tt.wantCode, tt.wantBody)
			}
			if len(queue.jobs) != 1 || queue.jobs[0].DeliveryID != "delivery-123" {
				t.Errorf("jobs = %+v, want one for delivery-123", queue.jobs)
			}
			if !queue.hasDeadline {
				t.Error("enqueue context has no deadline")
			}
			assertLogsClean(t, logs.String(), testSecret)
			if !strings.Contains(logs.String(), tt.wantLog) {
				t.Errorf("log lacks %q: %s", tt.wantLog, logs)
			}
		})
	}
}

// redisHandler returns a handler backed by the Redis at url.
func redisHandler(t *testing.T, url string) http.Handler {
	t.Helper()
	client, err := newRedisClient(url, "")
	if err != nil {
		t.Fatalf("new redis client: %v", err)
	}
	t.Cleanup(func() { client.Close() })
	return newHandler(redisPinger{client}, redisQueue{client}, []byte(testSecret))
}

// startRedis runs a Redis container and returns it with a client for inspection.
func startRedis(t *testing.T) (*tcredis.RedisContainer, string, *redis.Client) {
	t.Helper()
	container, err := tcredis.Run(context.Background(), "redis:7-alpine")
	testcontainers.CleanupContainer(t, container)
	if err != nil {
		t.Fatalf("start redis: %v", err)
	}
	url, client := connect(t, container)
	return container, url, client
}

func connect(t *testing.T, container *tcredis.RedisContainer) (string, *redis.Client) {
	t.Helper()
	url, err := container.ConnectionString(context.Background())
	if err != nil {
		t.Fatalf("connection string: %v", err)
	}
	opts, err := redis.ParseURL(url)
	if err != nil {
		t.Fatalf("parse url: %v", err)
	}
	client := redis.NewClient(opts)
	t.Cleanup(func() { client.Close() })
	return url, client
}

func entries(t *testing.T, client *redis.Client) []redis.XMessage {
	t.Helper()
	messages, err := client.XRange(context.Background(), "reviews:jobs", "-", "+").Result()
	if err != nil {
		t.Fatalf("read stream: %v", err)
	}
	return messages
}

func hasDedupeKey(t *testing.T, client *redis.Client, delivery string) bool {
	t.Helper()
	n, err := client.Exists(context.Background(), "dedupe:"+delivery).Result()
	if err != nil {
		t.Fatalf("check dedupe key: %v", err)
	}
	return n == 1
}

func TestEnqueueWithRealRedis(t *testing.T) {
	ctx := context.Background()
	_, url, inspect := startRedis(t)
	handler := redisHandler(t, url)
	opened := fixture(t, "pull_request.opened")

	// reset empties Redis, including its script cache.
	reset := func(t *testing.T) {
		t.Helper()
		captureLogs(t)
		if err := inspect.FlushAll(ctx).Err(); err != nil {
			t.Fatalf("flush: %v", err)
		}
		if err := inspect.ScriptFlush(ctx).Err(); err != nil {
			t.Fatalf("flush scripts: %v", err)
		}
	}
	post := func(t *testing.T, handler http.Handler, delivery string, wantCode int, wantBody string) {
		t.Helper()
		code, body := serve(handler, pullRequestRequest(delivery, opened))
		if code != wantCode || body != wantBody {
			t.Fatalf("response = %d %s, want %d %s", code, body, wantCode, wantBody)
		}
	}
	wantEntries := func(t *testing.T, want int) {
		t.Helper()
		if got := len(entries(t, inspect)); got != want {
			t.Fatalf("stream entries = %d, want %d", got, want)
		}
	}

	t.Run("queues one entry matching the job contract", func(t *testing.T) {
		reset(t)
		before := time.Now().UTC().Truncate(time.Second)
		post(t, handler, "d-1", http.StatusAccepted, queuedBody)

		wantEntries(t, 1)
		values := entries(t, inspect)[0].Values
		payload, ok := values["payload"].(string)
		if len(values) != 1 || !ok {
			t.Fatalf("fields = %v, want only payload", values)
		}
		var got map[string]any
		if err := json.Unmarshal([]byte(payload), &got); err != nil {
			t.Fatalf("decode payload: %v", err)
		}
		stamp, _ := got["enqueued_at"].(string)
		at, err := time.Parse(time.RFC3339, stamp)
		if err != nil || at.Before(before) || at.After(time.Now()) {
			t.Errorf("enqueued_at = %q", stamp)
		}
		delete(got, "enqueued_at")
		want := map[string]any{
			"delivery_id": "d-1",
			"repo":        "rl-fixture-org/widget-service",
			"pr_number":   float64(42),
			"head_sha":    "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d",
			"action":      "opened",
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("payload = %v, want %v", got, want)
		}

		ttl, err := inspect.TTL(ctx, "dedupe:d-1").Result()
		if err != nil || ttl > 24*time.Hour || ttl < 24*time.Hour-time.Minute {
			t.Errorf("dedupe TTL = %s (err %v), want 24h", ttl, err)
		}
	})

	t.Run("repeated delivery ID queues once", func(t *testing.T) {
		reset(t)
		post(t, handler, "d-1", http.StatusAccepted, queuedBody)
		post(t, handler, "d-1", http.StatusOK, duplicateBody)
		post(t, handler, "d-1", http.StatusOK, duplicateBody)
		wantEntries(t, 1)
		post(t, handler, "d-2", http.StatusAccepted, queuedBody)
		wantEntries(t, 2)
	})

	t.Run("concurrent deliveries queue once", func(t *testing.T) {
		reset(t)
		var wg sync.WaitGroup
		var queued, duplicate atomic.Int32
		for range 20 {
			wg.Go(func() {
				switch code, _ := serve(handler, pullRequestRequest("d-1", opened)); code {
				case http.StatusAccepted:
					queued.Add(1)
				case http.StatusOK:
					duplicate.Add(1)
				}
			})
		}
		wg.Wait()
		if queued.Load() != 1 || duplicate.Load() != 19 {
			t.Errorf("queued = %d, duplicate = %d, want 1 and 19", queued.Load(), duplicate.Load())
		}
		wantEntries(t, 1)
	})

	t.Run("rejected and ignored webhooks write nothing", func(t *testing.T) {
		reset(t)
		unsigned := pullRequestRequest("d-1", opened)
		unsigned.Header.Del("X-Hub-Signature-256")
		wrong := pullRequestRequest("d-2", opened)
		wrong.Header.Set("X-Hub-Signature-256", sign("other-secret", opened))
		push := pullRequestRequest("d-3", fixture(t, "push"))
		push.Header.Set("X-GitHub-Event", "push")

		for _, tt := range []struct {
			req  *http.Request
			want int
		}{
			{unsigned, http.StatusUnauthorized},
			{wrong, http.StatusUnauthorized},
			{push, http.StatusOK},
			{pullRequestRequest("d-4", fixture(t, "pull_request.closed")), http.StatusOK},
			{pullRequestRequest("d-5", fixture(t, "pull_request.opened_draft")), http.StatusOK},
			{pullRequestRequest("d-6", "not json"), http.StatusBadRequest},
		} {
			if code, body := serve(handler, tt.req); code != tt.want {
				t.Errorf("response = %d %s, want %d", code, body, tt.want)
			}
		}
		if n, err := inspect.DBSize(ctx).Result(); err != nil || n != 0 {
			t.Errorf("keys in redis = %d (err %v), want 0", n, err)
		}
	})

	t.Run("failed XADD leaves no dedupe key", func(t *testing.T) {
		reset(t)
		// XADD fails with WRONGTYPE after SET NX has succeeded.
		if err := inspect.Set(ctx, "reviews:jobs", "not a stream", 0).Err(); err != nil {
			t.Fatalf("set: %v", err)
		}
		post(t, handler, "d-1", http.StatusServiceUnavailable, unavailableBody)
		if hasDedupeKey(t, inspect, "d-1") {
			t.Error("dedupe key left behind")
		}

		if err := inspect.Del(ctx, "reviews:jobs").Err(); err != nil {
			t.Fatalf("del: %v", err)
		}
		post(t, handler, "d-1", http.StatusAccepted, queuedBody)
		wantEntries(t, 1)
	})

	t.Run("rejected writes leave no dedupe key", func(t *testing.T) {
		reset(t)
		if err := inspect.ConfigSet(ctx, "maxmemory", "1").Err(); err != nil {
			t.Fatalf("limit memory: %v", err)
		}
		defer inspect.ConfigSet(ctx, "maxmemory", "0")
		post(t, handler, "d-1", http.StatusServiceUnavailable, unavailableBody)
		if hasDedupeKey(t, inspect, "d-1") {
			t.Error("dedupe key left behind")
		}
		wantEntries(t, 0)
	})

	t.Run("cancelled request writes nothing", func(t *testing.T) {
		reset(t)
		cancelled, cancel := context.WithCancel(ctx)
		cancel()
		code, _ := serve(handler, pullRequestRequest("d-1", opened).WithContext(cancelled))
		if code != http.StatusServiceUnavailable {
			t.Errorf("status = %d, want 503", code)
		}
		if hasDedupeKey(t, inspect, "d-1") {
			t.Error("dedupe key left behind")
		}
		wantEntries(t, 0)
	})

	// The one case where a 503 leaves a dedupe key: Redis ran the enqueue but
	// the reply was lost. The key must then have its job, queued exactly once.
	for _, cached := range []bool{false, true} {
		name := "lost reply, script not cached"
		if cached {
			name = "lost reply, script cached"
		}
		t.Run(name, func(t *testing.T) {
			reset(t)
			proxyURL, armed := lossyProxy(t, inspect.Options().Addr)
			proxied := redisHandler(t, proxyURL)
			// Open the connection first, so only the enqueue reply is dropped.
			post(t, proxied, "warm-up", http.StatusAccepted, queuedBody)
			if !cached {
				if err := inspect.ScriptFlush(ctx).Err(); err != nil {
					t.Fatalf("flush scripts: %v", err)
				}
			}
			if err := inspect.Del(ctx, "reviews:jobs").Err(); err != nil {
				t.Fatalf("del: %v", err)
			}

			armed.Store(true)
			// A client that retried the script would answer "duplicate" here.
			post(t, proxied, "d-1", http.StatusServiceUnavailable, unavailableBody)
			if armed.Load() {
				t.Fatal("the proxy dropped no reply")
			}

			wantEntries(t, 1)
			if !hasDedupeKey(t, inspect, "d-1") {
				t.Error("job queued without its dedupe key")
			}
			post(t, handler, "d-1", http.StatusOK, duplicateBody)
			wantEntries(t, 1)
		})
	}
}

// lossyProxy forwards to a Redis server. Once armed, it lets the next script
// run on the server and then drops the connection instead of returning the
// reply. It drops only once, so a retry would get through.
func lossyProxy(t *testing.T, target string) (url string, armed *atomic.Bool) {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	t.Cleanup(func() { listener.Close() })
	armed = &atomic.Bool{}

	forward := func(client net.Conn) {
		server, err := net.Dial("tcp", target)
		if err != nil {
			client.Close()
			return
		}
		var drop atomic.Bool
		go func() {
			defer server.Close()
			buf := make([]byte, 64<<10)
			for {
				n, err := client.Read(buf)
				if err != nil {
					return
				}
				// Only the full script text carries XADD. EVALSHA of an uncached
				// script changes nothing, so its reply is let through.
				request := bytes.ToLower(buf[:n])
				if armed.Load() && bytes.Contains(request, []byte("eval")) &&
					(bytes.Contains(request, []byte("xadd")) || scriptCached(target)) {
					armed.Store(false)
					drop.Store(true)
				}
				if _, err := server.Write(buf[:n]); err != nil {
					return
				}
			}
		}()
		go func() {
			defer client.Close()
			buf := make([]byte, 64<<10)
			for {
				n, err := server.Read(buf)
				if err != nil || drop.Load() {
					return
				}
				if _, err := client.Write(buf[:n]); err != nil {
					return
				}
			}
		}()
	}
	go func() {
		for {
			client, err := listener.Accept()
			if err != nil {
				return
			}
			go forward(client)
		}
	}()
	return "redis://" + listener.Addr().String(), armed
}

func scriptCached(addr string) bool {
	client := redis.NewClient(&redis.Options{Addr: addr})
	defer client.Close()
	cached, err := enqueueScript.Exists(context.Background(), client).Result()
	return err == nil && len(cached) == 1 && cached[0]
}

func TestEnqueueWithRedisStopped(t *testing.T) {
	ctx := context.Background()
	captureLogs(t)
	container, url, inspect := startRedis(t)
	handler := redisHandler(t, url)
	opened := fixture(t, "pull_request.opened")

	// Shows afterwards that data survived the restart, so a left-behind key would.
	if code, body := serve(handler, pullRequestRequest("before", opened)); code != http.StatusAccepted {
		t.Fatalf("with redis running: response = %d %s, want 202", code, body)
	}
	if err := inspect.Save(ctx).Err(); err != nil {
		t.Fatalf("save: %v", err)
	}
	if err := container.Stop(ctx, nil); err != nil {
		t.Fatalf("stop redis: %v", err)
	}

	for range 3 {
		start := time.Now()
		code, body := serve(handler, pullRequestRequest("while-down", opened))
		if code != http.StatusServiceUnavailable || body != unavailableBody {
			t.Fatalf("with redis stopped: response = %d %s, want 503", code, body)
		}
		if elapsed := time.Since(start); elapsed > enqueueTimeout+500*time.Millisecond {
			t.Errorf("503 took %s, want at most about %s", elapsed, enqueueTimeout)
		}
	}

	if err := container.Start(ctx); err != nil {
		t.Fatalf("restart redis: %v", err)
	}
	// The published port can change across a restart.
	url, inspect = connect(t, container)
	if err := waitForPing(ctx, inspect); err != nil {
		t.Fatalf("redis did not come back: %v", err)
	}
	if !hasDedupeKey(t, inspect, "before") {
		t.Fatal("data did not survive the restart")
	}
	if hasDedupeKey(t, inspect, "while-down") {
		t.Error("dedupe key left behind")
	}

	handler = redisHandler(t, url)
	if code, body := serve(handler, pullRequestRequest("while-down", opened)); code != http.StatusAccepted {
		t.Fatalf("redelivery: response = %d %s, want 202", code, body)
	}
	if got := len(entries(t, inspect)); got != 2 {
		t.Errorf("stream entries = %d, want 2", got)
	}
}

func waitForPing(ctx context.Context, client *redis.Client) (err error) {
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); {
		if err = client.Ping(ctx).Err(); err == nil {
			return nil
		}
		time.Sleep(100 * time.Millisecond)
	}
	return err
}

// A Redis that accepts connections but never replies must still yield a prompt 503.
func TestEnqueueTimesOutOnUnresponsiveRedis(t *testing.T) {
	captureLogs(t)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer listener.Close()
	handler := redisHandler(t, "redis://"+listener.Addr().String())

	start := time.Now()
	code, body := serve(handler, pullRequestRequest("d-1", fixture(t, "pull_request.opened")))
	if code != http.StatusServiceUnavailable || body != unavailableBody {
		t.Fatalf("response = %d %s, want 503", code, body)
	}
	if elapsed := time.Since(start); elapsed > enqueueTimeout+500*time.Millisecond {
		t.Errorf("503 took %s, want about %s", elapsed, enqueueTimeout)
	}
}
