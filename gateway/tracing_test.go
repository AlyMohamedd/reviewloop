package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
)

// ctxQueue remembers the context Enqueue was called with.
type ctxQueue struct{ ctx context.Context }

func (c *ctxQueue) Enqueue(ctx context.Context, j job) (bool, error) { c.ctx = ctx; return true, nil }

func observed(t *testing.T) (*tracing, *tracetest.InMemoryExporter) {
	t.Helper()
	exp := tracetest.NewInMemoryExporter()
	return newTracingWith(sdktrace.NewSimpleSpanProcessor(exp)), exp
}

func openedWebhook(t *testing.T) *http.Request {
	t.Helper()
	body := loadFixture(t, "pull_request.opened")
	req := httptest.NewRequest("POST", "/webhooks/github", strings.NewReader(body))
	req.Header.Set("X-GitHub-Event", "pull_request")
	req.Header.Set("X-GitHub-Delivery", "delivery-secret-id-42")
	req.Header.Set("X-Hub-Signature-256", sign(testSecret, body))
	return req
}

func TestTracingIsOffWithoutAnEndpoint(t *testing.T) {
	for _, value := range []string{"", "   "} {
		if tr := newTracing(func(string) string { return value }); tr != nil {
			t.Errorf("endpoint %q: tracing is on", value)
		}
	}
	var off *tracing
	ctx, span := off.start(context.Background(), "x")
	span.End()
	if id := traceID(ctx); id != "" || traceparentOf(ctx) != "" {
		t.Errorf("an off tracer left a trace behind: %q %q", id, traceparentOf(ctx))
	}
	off.shutdown(context.Background()) // must not panic
}

func TestOffMeansNoTraceparentReachesTheQueue(t *testing.T) {
	q := &ctxQueue{}
	rec := httptest.NewRecorder()
	newHandlerObserved(fakePinger{}, q, []byte(testSecret), newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), nil, nil).
		ServeHTTP(rec, openedWebhook(t))
	if rec.Code != http.StatusAccepted {
		t.Fatalf("status %d", rec.Code)
	}
	if got := traceparentOf(q.ctx); got != "" {
		t.Errorf("traceparent = %q with tracing off", got)
	}
}

func TestTheWebhookSpanCarriesTheTraceToTheQueue(t *testing.T) {
	tr, exp := observed(t)
	q := &ctxQueue{}
	rec := httptest.NewRecorder()
	newHandlerObserved(fakePinger{}, q, []byte(testSecret), newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), nil, tr).
		ServeHTTP(rec, openedWebhook(t))
	if rec.Code != http.StatusAccepted {
		t.Fatalf("status %d", rec.Code)
	}
	spans := exp.GetSpans()
	if len(spans) != 2 {
		t.Fatalf("%d spans, want gateway.webhook and gateway.enqueue", len(spans))
	}
	names := map[string]tracetest.SpanStub{}
	for _, s := range spans {
		names[s.Name] = s
	}
	webhook, enqueue := names["gateway.webhook"], names["gateway.enqueue"]
	if webhook.Name == "" || enqueue.Name == "" {
		t.Fatalf("span names: %v", names)
	}
	if enqueue.Parent.SpanID() != webhook.SpanContext.SpanID() {
		t.Error("enqueue is not a child of the webhook span")
	}
	// traceparent: version-traceid-spanid-flags, of the enqueue span (the one in the context).
	want := "00-" + enqueue.SpanContext.TraceID().String() + "-" + enqueue.SpanContext.SpanID().String() + "-01"
	if got := traceparentOf(q.ctx); got != want {
		t.Errorf("traceparent = %q, want %q", got, want)
	}
	if got := webhook.Attributes; len(got) != 1 || string(got[0].Key) != "reviewloop.outcome" || got[0].Value.AsString() != "accepted" {
		t.Errorf("webhook attributes = %v", got)
	}
}

func TestNoDataInAnySpan(t *testing.T) {
	tr, exp := observed(t)
	// Every outcome that reaches a span: accepted, a bad signature, an ignored event.
	for _, req := range []*http.Request{openedWebhook(t), func() *http.Request {
		r := openedWebhook(t)
		r.Header.Set("X-Hub-Signature-256", "sha256=00")
		return r
	}(), func() *http.Request {
		body := loadFixture(t, "ping")
		r := httptest.NewRequest("POST", "/webhooks/github", strings.NewReader(body))
		r.Header.Set("X-GitHub-Event", "ping")
		r.Header.Set("X-GitHub-Delivery", "delivery-secret-id-42")
		r.Header.Set("X-Hub-Signature-256", sign(testSecret, body))
		return r
	}()} {
		newHandlerObserved(fakePinger{}, &fakeQueue{}, []byte(testSecret), newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), nil, tr).
			ServeHTTP(httptest.NewRecorder(), req)
	}
	dump, err := json.Marshal(exp.GetSpans())
	if err != nil {
		t.Fatal(err)
	}
	text := string(dump)
	for _, forbidden := range []string{"delivery-secret-id-42", testSecret, "sha256=", "head_sha", "rl-fixture-org", "widget-service", "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d"} {
		if strings.Contains(text, forbidden) {
			t.Errorf("a span contains %q", forbidden)
		}
	}
	for _, s := range exp.GetSpans() {
		for _, a := range s.Attributes {
			if a.Key != "reviewloop.outcome" {
				t.Errorf("span %s has attribute %s", s.Name, a.Key)
			}
		}
	}
	if len(exp.GetSpans()) < 3 {
		t.Errorf("expected spans for the three requests, got %d", len(exp.GetSpans()))
	}
}

func TestAnUnreachableCollectorNeitherFailsNorDelaysARequest(t *testing.T) {
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
	tr := newTracing(func(string) string { return "http://127.0.0.1:9" })
	if tr == nil {
		t.Fatal("tracing is off")
	}
	q := &ctxQueue{}
	start := time.Now()
	rec := httptest.NewRecorder()
	newHandlerObserved(fakePinger{}, q, []byte(testSecret), newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), nil, tr).
		ServeHTTP(rec, openedWebhook(t))
	if rec.Code != http.StatusAccepted || time.Since(start) > time.Second {
		t.Errorf("status %d after %v", rec.Code, time.Since(start))
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	begin := time.Now()
	tr.shutdown(ctx)
	if time.Since(begin) > 6*time.Second {
		t.Errorf("shutdown took %v", time.Since(begin))
	}
}

func TestTheStreamEntryCarriesTheTraceparentOnlyWhenTracingIsOn(t *testing.T) {
	_, _, client := startRedis(t)
	tr, _ := observed(t)
	q := redisQueue{client}
	ctx := context.Background()

	// Off: the entry is exactly what it was before tracing existed.
	if queued, err := q.Enqueue(ctx, job{DeliveryID: "d-off", Repo: "o/r", PRNumber: 1, HeadSHA: "a"}); err != nil || !queued {
		t.Fatalf("enqueue off: %v %v", queued, err)
	}
	// On: a traceparent field next to the payload.
	spanCtx, span := tr.start(ctx, "gateway.enqueue")
	if queued, err := q.Enqueue(spanCtx, job{DeliveryID: "d-on", Repo: "o/r", PRNumber: 2, HeadSHA: "b"}); err != nil || !queued {
		t.Fatalf("enqueue on: %v %v", queued, err)
	}
	span.End()

	got := entries(t, client)
	if len(got) != 2 {
		t.Fatalf("%d entries", len(got))
	}
	if len(got[0].Values) != 1 || got[0].Values["payload"] == nil {
		t.Errorf("entry without tracing has fields %v, want payload only", got[0].Values)
	}
	if want := traceparentOf(spanCtx); want == "" || got[1].Values["traceparent"] != want || got[1].Values["payload"] == nil {
		t.Errorf("entry with tracing has fields %v, want traceparent %q", got[1].Values, want)
	}
}
