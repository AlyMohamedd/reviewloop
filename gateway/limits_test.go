package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"time"
)

const (
	testBudget = 8 << 20
	testSmall  = 64 << 10
	testHold   = 1 << 20
)

func testLimiter() *bodyLimiter { return newBodyLimiter(testBudget, testSmall, testHold) }

func limitedHandler(l *bodyLimiter, q enqueuer) http.Handler {
	return newHandlerWithLimiter(fakePinger{}, q, []byte(testSecret), l)
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// gate is a request body that blocks in Read until released, so a test can
// hold a request in flight and look at the limiter meanwhile.
type gate struct {
	r       io.Reader
	started chan struct{}
	release chan struct{}
	once    sync.Once
}

func newGate(r io.Reader) *gate {
	return &gate{r: r, started: make(chan struct{}), release: make(chan struct{})}
}

func (g *gate) Read(p []byte) (int, error) {
	g.once.Do(func() { close(g.started) })
	<-g.release
	return g.r.Read(p)
}

// forbidden fails the test if anything reads it.
type forbidden struct{ t *testing.T }

func (f forbidden) Read([]byte) (int, error) {
	f.t.Error("the body was read although the request was refused")
	return 0, io.EOF
}

func request(body io.Reader, length int64, signature string) *http.Request {
	req := httptest.NewRequest("POST", "/webhooks/github", body)
	req.ContentLength = length
	req.Header.Set("X-GitHub-Delivery", "delivery-123")
	if signature != "" {
		req.Header.Set("X-Hub-Signature-256", signature)
	}
	return req
}

func TestRequestHoldsItsDeclaredLength(t *testing.T) {
	captureLogs(t)
	l := testLimiter()
	body := strings.Repeat("a", 300<<10)
	g := newGate(strings.NewReader(body))
	done := make(chan struct{})
	go func() {
		defer close(done)
		limitedHandler(l, &fakeQueue{}).ServeHTTP(httptest.NewRecorder(), request(g, int64(len(body)), ""))
	}()
	<-g.started
	if got := l.inFlight(); got != int64(len(body)) {
		t.Errorf("inFlight while reading = %d, want %d", got, len(body))
	}
	close(g.release)
	<-done
	if got := l.inFlight(); got != 0 {
		t.Errorf("inFlight after the request = %d, want 0", got)
	}
}

func TestUnknownLengthReservesTheWholeLimit(t *testing.T) {
	captureLogs(t)
	// A budget that cannot hold maxBodyBytes refuses a chunked request at once.
	small := newBodyLimiter(maxBodyBytes-1, testSmall, testHold)
	rec := httptest.NewRecorder()
	limitedHandler(small, &fakeQueue{}).ServeHTTP(rec, request(forbidden{t}, -1, ""))
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", rec.Code)
	}

	l := newBodyLimiter(2*maxBodyBytes, testSmall, testHold)
	g := newGate(strings.NewReader("{}"))
	done := make(chan struct{})
	go func() {
		defer close(done)
		limitedHandler(l, &fakeQueue{}).ServeHTTP(httptest.NewRecorder(), request(g, -1, ""))
	}()
	<-g.started
	if got := l.inFlight(); got != maxBodyBytes {
		t.Errorf("inFlight for a chunked body = %d, want %d", got, int64(maxBodyBytes))
	}
	close(g.release)
	<-done
	if got := l.inFlight(); got != 0 {
		t.Errorf("inFlight after the request = %d, want 0", got)
	}
}

func TestRefusedRequestEnqueuesNothingAndReadsNothing(t *testing.T) {
	logs := captureLogs(t)
	l := testLimiter()
	if !l.tryAcquire(testBudget - testHold) { // the large ceiling is used up
		t.Fatal("setup")
	}
	queue := &fakeQueue{}
	body := fixture(t, "pull_request.opened")
	padded := body + strings.Repeat(" ", 2<<20) // a large body, declared in full
	req := request(forbidden{t}, int64(len(padded)), sign(testSecret, padded))
	req.Header.Set("X-GitHub-Event", "pull_request")
	rec := httptest.NewRecorder()
	limitedHandler(l, queue).ServeHTTP(rec, req)

	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", rec.Code)
	}
	if got := strings.TrimSpace(rec.Body.String()); got != `{"status":"busy"}` {
		t.Errorf("body = %s", got)
	}
	if rec.Header().Get("Retry-After") == "" {
		t.Error("no Retry-After header")
	}
	if rec.Header().Get("Connection") != "close" {
		t.Error("the connection is not closed, so the unread body would be drained")
	}
	if len(queue.jobs) != 0 {
		t.Errorf("%d jobs were enqueued by a refused request", len(queue.jobs))
	}
	if !strings.Contains(logs.String(), `"delivery_id":"delivery-123"`) || !strings.Contains(logs.String(), "refused") {
		t.Errorf("refusal not logged with the delivery ID: %s", logs.String())
	}
	if got := l.inFlight(); got != testBudget-testHold {
		t.Errorf("inFlight = %d, a refused request changed it", got)
	}
}

func TestSmallRequestsAreAdmittedWhileLargeOnesFillTheBudget(t *testing.T) {
	captureLogs(t)
	l := testLimiter()
	l.tryAcquire(testBudget - testHold) // large bodies hold everything they may
	body := fixture(t, "pull_request.opened")
	queue := &fakeQueue{}
	code, _ := serve(limitedHandler(l, queue), pullRequestRequest("d-small", body))
	if code != http.StatusAccepted {
		t.Errorf("a normal webhook got %d while large uploads fill the budget, want 202", code)
	}
	if len(queue.jobs) != 1 {
		t.Errorf("%d jobs queued, want 1", len(queue.jobs))
	}
}

func TestCapacityIsReleasedOnEveryPath(t *testing.T) {
	huge := strings.Repeat("a", 100<<10)
	valid := fixture(t, "pull_request.opened")

	tests := []struct {
		name  string
		req   func() *http.Request
		queue enqueuer
		code  int
	}{
		{"queued", func() *http.Request { return pullRequestRequest("d1", valid) }, &fakeQueue{}, 202},
		{"duplicate", func() *http.Request { return pullRequestRequest("d2", valid) }, &fakeQueue{duplicate: true}, 200},
		{"redis down", func() *http.Request { return pullRequestRequest("d3", valid) }, &fakeQueue{err: errors.New("down")}, 503},
		{"unsigned", func() *http.Request { return request(strings.NewReader(huge), int64(len(huge)), "") }, &fakeQueue{}, 401},
		{"bad signature", func() *http.Request {
			return request(strings.NewReader(huge), int64(len(huge)), sign("other", huge))
		}, &fakeQueue{}, 401},
		{"signed, malformed payload", func() *http.Request {
			r := request(strings.NewReader("{"), 1, sign(testSecret, "{"))
			r.Header.Set("X-GitHub-Event", "pull_request")
			return r
		}, &fakeQueue{}, 400},
		{"read error", func() *http.Request {
			return request(iotest.ErrReader(errors.New("connection reset")), 5000, "")
		}, &fakeQueue{}, 400},
		{"body shorter than declared", func() *http.Request {
			return request(strings.NewReader("abc"), 5000, "")
		}, &fakeQueue{}, 400},
		{"declared over the limit", func() *http.Request {
			return request(forbidden{t}, maxBodyBytes+1, "")
		}, &fakeQueue{}, 413},
		{"chunked over the limit", func() *http.Request {
			return request(&endless{}, -1, "")
		}, &fakeQueue{}, 413},
		{"client gone during the body", func() *http.Request {
			return request(canceller{}, 5000, "")
		}, &fakeQueue{}, 400},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			captureLogs(t)
			l := newBodyLimiter(4*maxBodyBytes, testSmall, testHold)
			rec := httptest.NewRecorder()
			limitedHandler(l, tt.queue).ServeHTTP(rec, tt.req())
			if rec.Code != tt.code {
				t.Fatalf("status = %d, want %d", rec.Code, tt.code)
			}
			if got := l.inFlight(); got != 0 {
				t.Errorf("inFlight = %d after the request, want 0", got)
			}
		})
	}
}

// canceller fails the read the way a connection closed by the client does.
type canceller struct{}

func (canceller) Read([]byte) (int, error) { return 0, context.Canceled }

type panicQueue struct{}

func (panicQueue) Enqueue(context.Context, job) (bool, error) { panic("boom") }

func TestCapacityIsReleasedWhenTheHandlerPanics(t *testing.T) {
	captureLogs(t)
	l := testLimiter()
	func() {
		defer func() {
			if recover() == nil {
				t.Error("expected the panic to propagate")
			}
		}()
		limitedHandler(l, panicQueue{}).ServeHTTP(httptest.NewRecorder(),
			pullRequestRequest("d-panic", fixture(t, "pull_request.opened")))
	}()
	if got := l.inFlight(); got != 0 {
		t.Errorf("inFlight = %d after a panic, want 0", got)
	}
}

func TestHealthEndpointsDoNotUseTheBudget(t *testing.T) {
	l := testLimiter()
	l.tryAcquire(testBudget - testHold)       // completely full: large bodies at their ceiling,
	for i := 0; i < testHold/testSmall; i++ { // small ones using the headroom
		l.tryAcquire(testSmall)
	}
	h := limitedHandler(l, &fakeQueue{})
	for _, path := range []string{"/healthz", "/readyz"} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest("GET", path, nil))
		if rec.Code != http.StatusOK {
			t.Errorf("%s = %d with the budget used up, want 200", path, rec.Code)
		}
	}
	if got := l.inFlight(); got != testBudget {
		t.Errorf("inFlight = %d, health checks changed it", got)
	}
}

func startServer(t *testing.T, l *bodyLimiter, tune func(*http.Server)) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	srv := newServer(ln.Addr().String(), limitedHandler(l, &fakeQueue{}))
	if tune != nil {
		tune(srv)
	}
	go srv.Serve(ln)
	t.Cleanup(func() { srv.Close() })
	return ln.Addr().String()
}

// slowBody delivers bytes in pieces, pausing between them, so uploads overlap.
type slowBody struct {
	left  int
	chunk int
	pause time.Duration
}

func (s *slowBody) Read(p []byte) (int, error) {
	if s.left == 0 {
		return 0, io.EOF
	}
	time.Sleep(s.pause)
	n := min(len(p), s.chunk, s.left)
	for i := 0; i < n; i++ {
		p[i] = 'a'
	}
	s.left -= n
	return n, nil
}

func TestManyConcurrentLargeUnsignedUploadsStayWithinTheBudget(t *testing.T) {
	captureLogs(t)
	l := testLimiter()
	addr := startServer(t, l, nil)
	client := &http.Client{Transport: &http.Transport{MaxIdleConnsPerHost: 100}, Timeout: 30 * time.Second}

	const uploads = 80
	const size = 3 << 20 // two fit in the budget, a third does not
	var unauthorized, busy, other atomic.Int64
	var wg sync.WaitGroup
	for i := 0; i < uploads; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			req, _ := http.NewRequest("POST", "http://"+addr+"/webhooks/github",
				&slowBody{left: size, chunk: 256 << 10, pause: 5 * time.Millisecond})
			req.ContentLength = size
			resp, err := client.Do(req)
			if err != nil {
				// A refused request closes the connection with its body unread.
				busy.Add(1)
				return
			}
			io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			switch resp.StatusCode {
			case http.StatusUnauthorized:
				unauthorized.Add(1)
			case http.StatusServiceUnavailable:
				busy.Add(1)
			default:
				other.Add(1)
			}
		}()
	}
	wg.Wait()

	if other.Load() != 0 {
		t.Errorf("%d responses were neither 401 nor 503", other.Load())
	}
	if unauthorized.Load() == 0 || busy.Load() == 0 {
		t.Errorf("401s = %d, 503s = %d; the test should see both admitted and refused uploads",
			unauthorized.Load(), busy.Load())
	}
	if peak := l.peak(); peak > testBudget {
		t.Errorf("peak in-flight body bytes = %d, over the budget %d", peak, testBudget)
	} else if peak < 2*size {
		t.Errorf("peak = %d; uploads did not overlap enough to test the bound", peak)
	}
	waitFor(t, "capacity to be released", func() bool { return l.inFlight() == 0 })

	// Capacity has recovered: a signed webhook is queued.
	body := fixture(t, "pull_request.opened")
	req, _ := http.NewRequest("POST", "http://"+addr+"/webhooks/github", strings.NewReader(body))
	req.Header.Set("X-GitHub-Event", "pull_request")
	req.Header.Set("X-GitHub-Delivery", "after-the-flood")
	req.Header.Set("X-Hub-Signature-256", sign(testSecret, body))
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusAccepted {
		t.Errorf("signed webhook after the uploads got %d, want 202", resp.StatusCode)
	}
	t.Logf("%d uploads of %d bytes: %d got 401, %d refused; peak %d of %d bytes",
		uploads, size, unauthorized.Load(), busy.Load(), l.peak(), int64(testBudget))
}

func TestHealthAnswersWhileUploadsHoldTheBudget(t *testing.T) {
	captureLogs(t)
	l := testLimiter()
	addr := startServer(t, l, nil)

	// Fill the large-body ceiling with real, stalled uploads.
	var conns []net.Conn
	for i := 0; i < 7; i++ {
		c, err := net.Dial("tcp", addr)
		if err != nil {
			t.Fatal(err)
		}
		conns = append(conns, c)
		fmt.Fprintf(c, "POST /webhooks/github HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\npartial", 1<<20)
	}
	t.Cleanup(func() {
		for _, c := range conns {
			c.Close()
		}
	})
	waitFor(t, "uploads to be admitted", func() bool { return l.inFlight() == 7<<20 })

	for _, path := range []string{"/healthz", "/readyz"} {
		resp, err := http.Get("http://" + addr + path)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Errorf("%s = %d while the budget is in use, want 200", path, resp.StatusCode)
		}
	}
}

func TestCapacityIsReleasedWhenTheClientDisconnects(t *testing.T) {
	captureLogs(t)
	l := testLimiter()
	addr := startServer(t, l, nil)
	c, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	fmt.Fprintf(c, "POST /webhooks/github HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\npartial", 2<<20)
	waitFor(t, "the upload to be admitted", func() bool { return l.inFlight() == 2<<20 })
	c.Close()
	waitFor(t, "capacity to be released after the disconnect", func() bool { return l.inFlight() == 0 })
}

func TestCapacityIsReleasedWhenTheReadTimesOut(t *testing.T) {
	captureLogs(t)
	l := testLimiter()
	addr := startServer(t, l, func(s *http.Server) { s.ReadTimeout = 300 * time.Millisecond })
	c, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	fmt.Fprintf(c, "POST /webhooks/github HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\npartial", 2<<20)
	waitFor(t, "the upload to be admitted", func() bool { return l.inFlight() == 2<<20 })
	// The client stays connected and silent: only the server's timeout frees it.
	waitFor(t, "capacity to be released after the read timeout", func() bool { return l.inFlight() == 0 })
}

func TestServerTimeoutsCoverTheBodyRead(t *testing.T) {
	s := newServer(":0", http.NotFoundHandler())
	if s.ReadTimeout <= 0 || s.ReadTimeout > 30*time.Second {
		t.Errorf("ReadTimeout = %v; it must be set, as it bounds how long a body read can hold capacity", s.ReadTimeout)
	}
	if s.ReadHeaderTimeout <= 0 {
		t.Error("ReadHeaderTimeout is not set")
	}
}
