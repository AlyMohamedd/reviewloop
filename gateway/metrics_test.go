package main

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

// M4-02: Prometheus metrics. Labels come from fixed sets only; a metrics
// failure never changes a response.

func loadFixture(t *testing.T, name string) string {
	t.Helper()
	data, err := os.ReadFile("testdata/" + name + ".json")
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func send(t *testing.T, m *metrics, queue enqueuer, event, body, signature string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest("POST", "/webhooks/github", strings.NewReader(body))
	req.Header.Set("X-GitHub-Delivery", "delivery-secret-id-42")
	req.Header.Set("X-GitHub-Event", event)
	if signature != "" {
		req.Header.Set("X-Hub-Signature-256", signature)
	}
	rec := httptest.NewRecorder()
	newHandlerWithMetrics(fakePinger{}, queue, []byte(testSecret),
		newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), m).ServeHTTP(rec, req)
	return rec
}

func scrape(t *testing.T, m *metrics) string {
	t.Helper()
	rec := httptest.NewRecorder()
	m.handler().ServeHTTP(rec, httptest.NewRequest("GET", "/metrics", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("scrape status = %d", rec.Code)
	}
	return rec.Body.String()
}

func counterLine(outcome string, n int) string {
	return `reviewloop_gateway_webhooks_total{outcome="` + outcome + `"} ` + string(rune('0'+n))
}

func TestEveryOutcomeIsCounted(t *testing.T) {
	opened := loadFixture(t, "pull_request.opened")
	ping := loadFixture(t, "ping")
	tests := []struct {
		name      string
		queue     enqueuer
		event     string
		body      string
		signature string
		wantCode  int
		outcome   string
	}{
		{"accepted", &fakeQueue{}, "pull_request", opened, sign(testSecret, opened), 202, "accepted"},
		{"duplicate", &fakeQueue{duplicate: true}, "pull_request", opened, sign(testSecret, opened), 200, "duplicate"},
		{"ignored", &fakeQueue{}, "ping", ping, sign(testSecret, ping), 200, "ignored"},
		{"bad signature", &fakeQueue{}, "pull_request", opened, sign("other", opened), 401, "bad_signature"},
		{"no signature", &fakeQueue{}, "pull_request", opened, "", 401, "bad_signature"},
		{"invalid body", &fakeQueue{}, "pull_request", "not json", sign(testSecret, "not json"), 400, "invalid"},
		{"enqueue failed", &fakeQueue{err: errors.New("redis down")}, "pull_request", opened, sign(testSecret, opened), 503, "enqueue_failed"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			m := newMetrics()
			rec := send(t, m, tt.queue, tt.event, tt.body, tt.signature)
			if rec.Code != tt.wantCode {
				t.Fatalf("status = %d, want %d", rec.Code, tt.wantCode)
			}
			out := scrape(t, m)
			if want := counterLine(tt.outcome, 1); !strings.Contains(out, want) {
				t.Errorf("missing %q in\n%s", want, out)
			}
			if !strings.Contains(out, `reviewloop_gateway_request_duration_seconds_count{route="webhook"} 1`) {
				t.Errorf("request duration not observed:\n%s", out)
			}
			// Every other outcome stays at zero.
			for _, other := range outcomes {
				if other != tt.outcome && strings.Contains(out, counterLine(other, 1)) {
					t.Errorf("outcome %s was counted too", other)
				}
			}
		})
	}
}

func TestRefusedBodiesAreCounted(t *testing.T) {
	m := newMetrics()
	req := httptest.NewRequest("POST", "/webhooks/github", strings.NewReader("x"))
	req.ContentLength = maxBodyBytes + 1
	rec := httptest.NewRecorder()
	newHandlerWithMetrics(fakePinger{}, &fakeQueue{}, []byte(testSecret),
		newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), m).ServeHTTP(rec, req)
	if rec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("status = %d", rec.Code)
	}
	if out := scrape(t, m); !strings.Contains(out, counterLine("too_large", 1)) {
		t.Errorf("too_large not counted:\n%s", out)
	}

	m = newMetrics()
	full := newBodyLimiter(10, 5, 0)
	req = httptest.NewRequest("POST", "/webhooks/github", strings.NewReader("0123456789abcdef"))
	rec = httptest.NewRecorder()
	newHandlerWithMetrics(fakePinger{}, &fakeQueue{}, []byte(testSecret), full, m).ServeHTTP(rec, req)
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d", rec.Code)
	}
	if out := scrape(t, m); !strings.Contains(out, counterLine("busy", 1)) {
		t.Errorf("busy not counted:\n%s", out)
	}
}

func TestEnqueueDurationAndHealthRoutes(t *testing.T) {
	m := newMetrics()
	opened := loadFixture(t, "pull_request.opened")
	send(t, m, &fakeQueue{}, "pull_request", opened, sign(testSecret, opened))
	h := newHandlerWithMetrics(fakePinger{}, &fakeQueue{}, nil, newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), m)
	for _, path := range []string{"/healthz", "/readyz"} {
		h.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("GET", path, nil))
	}
	out := scrape(t, m)
	for _, want := range []string{
		"reviewloop_gateway_enqueue_duration_seconds_count 1",
		`reviewloop_gateway_request_duration_seconds_count{route="healthz"} 1`,
		`reviewloop_gateway_request_duration_seconds_count{route="readyz"} 1`,
		"reviewloop_gateway_body_bytes_in_flight 0",
		"go_goroutines",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("missing %q in\n%s", want, out)
		}
	}
}

// Nothing from the request may reach the metric output: not the delivery id,
// the repository, the head commit, the signature or the secret.
func TestNoRequestDataInMetricOutput(t *testing.T) {
	m := newMetrics()
	opened := loadFixture(t, "pull_request.opened")
	signature := sign(testSecret, opened)
	send(t, m, &fakeQueue{}, "pull_request", opened, signature)
	send(t, m, &fakeQueue{}, "pull_request", opened, "sha256=deadbeef")
	out := scrape(t, m)
	q := &fakeQueue{}
	send(t, newMetrics(), q, "pull_request", opened, signature)
	forbidden := []string{"delivery-secret-id-42", testSecret, signature, "sha256="}
	for _, j := range q.jobs {
		forbidden = append(forbidden, j.Repo, j.HeadSHA)
	}
	for _, bad := range forbidden {
		if bad != "" && strings.Contains(out, bad) {
			t.Errorf("metric output contains %q", bad)
		}
	}
}

// A broken metrics object must not change what the sender gets.
func TestBrokenMetricsDoNotChangeTheResponse(t *testing.T) {
	opened := loadFixture(t, "pull_request.opened")
	m := newMetrics()
	m.webhooks = nil // using it panics
	m.requestDuration = nil
	m.enqueueDuration = nil
	rec := send(t, m, &fakeQueue{}, "pull_request", opened, sign(testSecret, opened))
	if rec.Code != http.StatusAccepted || strings.TrimSpace(rec.Body.String()) != `{"status":"queued"}` {
		t.Errorf("got %d %s", rec.Code, rec.Body.String())
	}
	rec = send(t, m, &fakeQueue{}, "pull_request", opened, "")
	if rec.Code != http.StatusUnauthorized {
		t.Errorf("got %d", rec.Code)
	}
}

func TestMetricsAreNotOnTheWebhookPort(t *testing.T) {
	h := newHandlerWithMetrics(fakePinger{}, &fakeQueue{}, nil, newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), newMetrics())
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("GET", "/metrics", nil))
	if rec.Code != http.StatusNotFound {
		t.Errorf("/metrics on the webhook handler = %d, want 404", rec.Code)
	}
}

func TestMetricsServer(t *testing.T) {
	m := newMetrics()
	srv, addr, err := startMetricsServer("127.0.0.1:0", m)
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	resp, err := http.Get("http://" + addr + "/metrics")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 || !strings.Contains(string(body), "reviewloop_gateway_webhooks_total") {
		t.Errorf("scrape: %d\n%s", resp.StatusCode, body)
	}
	resp, err = http.Get("http://" + addr + "/webhooks/github")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Errorf("webhook path on the metrics port = %d, want 404", resp.StatusCode)
	}
	// The address is already taken: an error, never a crash.
	if _, _, err := startMetricsServer(addr, m); err == nil {
		t.Error("expected an error for an address in use")
	}
	// Empty address: metrics off.
	if srv, _, err := startMetricsServer("", m); srv != nil || err != nil {
		t.Errorf("empty address = %v %v, want nil nil", srv, err)
	}
}

func TestMetricsAddrFromEnvironment(t *testing.T) {
	t.Setenv("METRICS_ADDR", "")
	if got := metricsAddr(); got != ":9100" {
		t.Errorf("default = %q", got)
	}
	t.Setenv("METRICS_ADDR", "127.0.0.1:9999")
	if got := metricsAddr(); got != "127.0.0.1:9999" {
		t.Errorf("set = %q", got)
	}
	t.Setenv("METRICS_ADDR", "off")
	if got := metricsAddr(); got != "" {
		t.Errorf("off = %q", got)
	}
}
