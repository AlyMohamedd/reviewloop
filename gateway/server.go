package main

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"time"
)

// readyTimeout bounds the Redis PING behind /readyz.
const readyTimeout = time.Second

type pinger interface {
	Ping(ctx context.Context) error
}

func newHandler(redis pinger) http.Handler {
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

	// Verification, filtering and enqueueing arrive in M1-03 to M1-05.
	mux.HandleFunc("POST /webhooks/github", func(w http.ResponseWriter, r *http.Request) {
		slog.Info("webhook not implemented", "delivery_id", r.Header.Get("X-GitHub-Delivery"))
		writeStatus(w, http.StatusNotImplemented, "not_implemented")
	})

	return mux
}

func writeStatus(w http.ResponseWriter, code int, status string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	// A write error means the client has gone; there is nothing to do.
	_ = json.NewEncoder(w).Encode(map[string]string{"status": status})
}
