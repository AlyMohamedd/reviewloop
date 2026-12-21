// Command gateway receives GitHub pull-request webhooks and queues review jobs.
package main

import (
	"context"
	"log/slog"
	"net/http"
	"os"
	"time"

	"github.com/redis/go-redis/v9"
)

const listenAddr = ":8080"

func main() {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stdout, nil)))

	redis.SetLogger(redisLogger{})
	client, err := redisClientFromEnv()
	if err != nil {
		slog.Error("startup failed", "error", err.Error())
		os.Exit(1)
	}
	defer client.Close()

	// Metrics on their own port. If it cannot be opened the gateway runs
	// without them: observability never keeps a webhook from being taken.
	// Tracing is off unless OTEL_EXPORTER_OTLP_ENDPOINT is set; it never fails a request.
	tr := newTracing(os.Getenv)
	if tr != nil {
		slog.Info("tracing on")
		defer func() {
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			tr.shutdown(ctx)
		}()
	}

	m := newMetrics()
	if msrv, addr, err := startMetricsServer(metricsAddr(), m); err != nil {
		slog.Warn("metrics server not started", "error", err.Error())
	} else if msrv != nil {
		defer msrv.Close()
		slog.Info("metrics listening", "addr", addr)
	}

	server := newServer(listenAddr, newHandlerObserved(redisPinger{client}, redisQueue{client}, webhookSecret(),
		newBodyLimiter(bodyBudget, smallBody, bodyHeadroom), m, tr))
	slog.Info("gateway listening", "addr", listenAddr)
	if err := server.ListenAndServe(); err != nil {
		slog.Error("server stopped", "error", err.Error())
		os.Exit(1)
	}
}

// newServer applies the connection timeouts. ReadTimeout runs from the moment
// the connection is accepted (or the previous response was written) until the
// whole request, body included, has been read, so a client that stalls while
// uploading cannot hold its body reservation for longer than that.
func newServer(addr string, handler http.Handler) *http.Server {
	return &http.Server{
		Addr:              addr,
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
}
