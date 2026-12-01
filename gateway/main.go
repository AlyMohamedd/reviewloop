// Command gateway receives GitHub pull-request webhooks and queues review jobs.
package main

import (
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
	client, err := newRedisClient(os.Getenv("REDIS_URL"))
	if err != nil {
		slog.Error("startup failed", "error", err.Error())
		os.Exit(1)
	}
	defer client.Close()

	server := &http.Server{
		Addr:              listenAddr,
		Handler:           newHandler(redisPinger{client}, redisQueue{client}, webhookSecret()),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	slog.Info("gateway listening", "addr", listenAddr)
	if err := server.ListenAndServe(); err != nil {
		slog.Error("server stopped", "error", err.Error())
		os.Exit(1)
	}
}
