package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"time"
)

// readyTimeout bounds the Redis PING behind /readyz.
const readyTimeout = time.Second

// maxBodyBytes bounds the webhook body, which is read before the sender is
// authenticated. GitHub caps payloads at 25 MB.
const maxBodyBytes = 25 << 20

type pinger interface {
	Ping(ctx context.Context) error
}

func newHandler(redis pinger, queue enqueuer, secret []byte) http.Handler {
	return newHandlerWithLimiter(redis, queue, secret, newBodyLimiter(bodyBudget, smallBody, bodyHeadroom))
}

func newHandlerWithLimiter(redis pinger, queue enqueuer, secret []byte, limiter *bodyLimiter) http.Handler {
	return newHandlerWithMetrics(redis, queue, secret, limiter, nil)
}

// newHandlerWithMetrics is the handler with its metrics; nil means none.
func newHandlerWithMetrics(redis pinger, queue enqueuer, secret []byte, limiter *bodyLimiter, m *metrics) http.Handler {
	return newHandlerObserved(redis, queue, secret, limiter, m, nil)
}

// newHandlerObserved also traces the webhook; a nil tracing means no traces.
func newHandlerObserved(redis pinger, queue enqueuer, secret []byte, limiter *bodyLimiter, m *metrics, tr *tracing) http.Handler {
	mux := http.NewServeMux()
	m.watchLimiter(limiter)

	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		defer m.observeRequest("healthz", time.Now())
		writeStatus(w, http.StatusOK, "ok")
	})

	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		defer m.observeRequest("readyz", time.Now())
		ctx, cancel := context.WithTimeout(r.Context(), readyTimeout)
		defer cancel()
		if err := redis.Ping(ctx); err != nil {
			slog.Warn("readiness check failed", "error", err.Error())
			writeStatus(w, http.StatusServiceUnavailable, "unavailable")
			return
		}
		writeStatus(w, http.StatusOK, "ready")
	})

	mux.HandleFunc("POST /webhooks/github", webhookHandler(queue, secret, limiter, m, tr))

	return mux
}

func webhookHandler(queue enqueuer, secret []byte, limiter *bodyLimiter, m *metrics, tr *tracing) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		defer m.observeRequest("webhook", time.Now())
		// The span has a fixed name and one fixed attribute, the outcome; the
		// delivery id is in the log line, next to the trace id, not in the span.
		spanCtx, span := tr.start(r.Context(), "gateway.webhook")
		defer span.End()
		outcome := func(name string) {
			m.outcome(name)
			setOutcome(span, name)
		}
		logger := slog.With("delivery_id", r.Header.Get("X-GitHub-Delivery"))
		if id := traceID(spanCtx); id != "" {
			logger = logger.With("trace_id", id)
		}

		// A declared length over the limit is refused without reading anything.
		if r.ContentLength > maxBodyBytes {
			logger.Warn("webhook rejected", "reason", "body too large")
			outcome("too_large")
			w.Header().Set("Connection", "close")
			writeStatus(w, http.StatusRequestEntityTooLarge, "payload_too_large")
			return
		}

		// Reserve the memory the body may take before reading any of it: its
		// declared length, or the whole limit when the length is not known
		// (chunked). Nothing is queued, and the body is not read, when it does
		// not fit. The reservation is released on every way out, a panic
		// included, and is held until the handler returns, so it also covers
		// the decoding below.
		weight := r.ContentLength
		if weight < 0 {
			weight = maxBodyBytes
		}
		if !limiter.tryAcquire(weight) {
			logger.Warn("webhook refused", "reason", "too much request body data in flight",
				"content_length", r.ContentLength)
			outcome("busy")
			w.Header().Set("Retry-After", "1")
			w.Header().Set("Connection", "close")
			writeStatus(w, http.StatusServiceUnavailable, "busy")
			return
		}
		defer limiter.release(weight)

		// The signature covers the raw bytes, so nothing may parse the body
		// before it is verified.
		body, err := readBody(w, r)
		if err != nil {
			var tooLarge *http.MaxBytesError
			if errors.As(err, &tooLarge) {
				logger.Warn("webhook rejected", "reason", "body too large")
				outcome("too_large")
				writeStatus(w, http.StatusRequestEntityTooLarge, "payload_too_large")
				return
			}
			logger.Warn("webhook rejected", "reason", "body read failed", "error", err.Error())
			outcome("invalid")
			writeStatus(w, http.StatusBadRequest, "bad_request")
			return
		}
		if !verifySignature(secret, body, r.Header.Get("X-Hub-Signature-256")) {
			logger.Warn("webhook rejected", "reason", "missing or invalid signature")
			outcome("bad_signature")
			writeStatus(w, http.StatusUnauthorized, "unauthorized")
			return
		}

		reviewJob, ignored, err := mapEvent(r.Header.Get("X-GitHub-Event"),
			r.Header.Get("X-GitHub-Delivery"), body, time.Now())
		if err != nil {
			logger.Warn("webhook rejected", "reason", err.Error())
			outcome("invalid")
			writeStatus(w, http.StatusBadRequest, "bad_request")
			return
		}
		if ignored != "" {
			logger.Info("webhook ignored", "reason", ignored)
			outcome("ignored")
			writeStatus(w, http.StatusOK, "ignored")
			return
		}

		ctx, cancel := context.WithTimeout(spanCtx, enqueueTimeout)
		defer cancel()
		ctx, enqueueSpan := tr.start(ctx, "gateway.enqueue")
		enqueueStart := time.Now()
		queued, err := queue.Enqueue(ctx, reviewJob)
		enqueueSpan.End()
		m.observeEnqueue(enqueueStart)
		if err != nil {
			logger.Error("enqueue failed", "error", err.Error())
			outcome("enqueue_failed")
			writeStatus(w, http.StatusServiceUnavailable, "unavailable")
			return
		}
		if !queued {
			logger.Info("duplicate delivery")
			outcome("duplicate")
			writeStatus(w, http.StatusOK, "duplicate")
			return
		}
		outcome("accepted")
		logger.Info("job queued", "repo", reviewJob.Repo,
			"pr_number", reviewJob.PRNumber, "head_sha", reviewJob.HeadSHA, "action", reviewJob.Action)
		writeStatus(w, http.StatusAccepted, "queued")
	}
}

// readBody reads the whole body into one buffer that is exactly as large as the
// reservation: the declared length, or maxBodyBytes when it is not known. It
// never grows or copies, so the reservation is the memory held.
func readBody(w http.ResponseWriter, r *http.Request) ([]byte, error) {
	reader := http.MaxBytesReader(w, r.Body, maxBodyBytes)
	if r.ContentLength >= 0 {
		buf := make([]byte, r.ContentLength)
		_, err := io.ReadFull(reader, buf)
		if err == io.ErrUnexpectedEOF {
			err = errors.New("body shorter than Content-Length")
		}
		return buf, err
	}
	buf := make([]byte, maxBodyBytes)
	n := 0
	for n < len(buf) {
		m, err := reader.Read(buf[n:])
		n += m
		if err == io.EOF {
			return buf[:n], nil
		}
		if err != nil {
			return nil, err
		}
	}
	// The buffer is full: the body is at the limit only if nothing follows.
	var one [1]byte
	m, err := reader.Read(one[:])
	if m > 0 {
		return nil, &http.MaxBytesError{Limit: maxBodyBytes}
	}
	if err == io.EOF {
		return buf, nil
	}
	return nil, err
}

func writeStatus(w http.ResponseWriter, code int, status string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	// A write error means the client has gone; there is nothing to do.
	_ = json.NewEncoder(w).Encode(map[string]string{"status": status})
}
