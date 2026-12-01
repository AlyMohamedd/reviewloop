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
	mux := http.NewServeMux()

	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		writeStatus(w, http.StatusOK, "ok")
	})

	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), readyTimeout)
		defer cancel()
		if err := redis.Ping(ctx); err != nil {
			slog.Warn("readiness check failed", "error", err.Error())
			writeStatus(w, http.StatusServiceUnavailable, "unavailable")
			return
		}
		writeStatus(w, http.StatusOK, "ready")
	})

	mux.HandleFunc("POST /webhooks/github", webhookHandler(queue, secret))

	return mux
}

func webhookHandler(queue enqueuer, secret []byte) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		logger := slog.With("delivery_id", r.Header.Get("X-GitHub-Delivery"))

		// The signature covers the raw bytes, so nothing may parse the body
		// before it is verified.
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBodyBytes))
		if err != nil {
			var tooLarge *http.MaxBytesError
			if errors.As(err, &tooLarge) {
				logger.Warn("webhook rejected", "reason", "body too large")
				writeStatus(w, http.StatusRequestEntityTooLarge, "payload_too_large")
				return
			}
			logger.Warn("webhook rejected", "reason", "body read failed", "error", err.Error())
			writeStatus(w, http.StatusBadRequest, "bad_request")
			return
		}
		if !verifySignature(secret, body, r.Header.Get("X-Hub-Signature-256")) {
			logger.Warn("webhook rejected", "reason", "missing or invalid signature")
			writeStatus(w, http.StatusUnauthorized, "unauthorized")
			return
		}

		reviewJob, ignored, err := mapEvent(r.Header.Get("X-GitHub-Event"),
			r.Header.Get("X-GitHub-Delivery"), body, time.Now())
		if err != nil {
			logger.Warn("webhook rejected", "reason", err.Error())
			writeStatus(w, http.StatusBadRequest, "bad_request")
			return
		}
		if ignored != "" {
			logger.Info("webhook ignored", "reason", ignored)
			writeStatus(w, http.StatusOK, "ignored")
			return
		}

		ctx, cancel := context.WithTimeout(r.Context(), enqueueTimeout)
		defer cancel()
		queued, err := queue.Enqueue(ctx, reviewJob)
		if err != nil {
			logger.Error("enqueue failed", "error", err.Error())
			writeStatus(w, http.StatusServiceUnavailable, "unavailable")
			return
		}
		if !queued {
			logger.Info("duplicate delivery")
			writeStatus(w, http.StatusOK, "duplicate")
			return
		}
		logger.Info("job queued", "repo", reviewJob.Repo,
			"pr_number", reviewJob.PRNumber, "head_sha", reviewJob.HeadSHA, "action", reviewJob.Action)
		writeStatus(w, http.StatusAccepted, "queued")
	}
}

func writeStatus(w http.ResponseWriter, code int, status string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	// A write error means the client has gone; there is nothing to do.
	_ = json.NewEncoder(w).Encode(map[string]string{"status": status})
}
