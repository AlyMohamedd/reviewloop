package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/redis/go-redis/v9"
)

func newRedisClient(url string) (*redis.Client, error) {
	opts, err := redis.ParseURL(url)
	if err != nil {
		// The parse error can echo the URL, including its password.
		return nil, errors.New("REDIS_URL is missing or not a valid Redis URL")
	}
	// Apply request deadlines to reads and writes, not only to dialing.
	opts.ContextTimeoutEnabled = true
	// No command retries: if a reply is lost after Redis ran the enqueue, a
	// retry would report the job it just queued as a duplicate. GitHub can
	// redeliver instead.
	opts.MaxRetries = -1
	// A dial outlives the request that started it, so keep it short too.
	opts.DialTimeout = time.Second
	opts.DialerRetries = 1
	return redis.NewClient(opts), nil
}

// redisPinger adapts a go-redis client to the pinger interface.
type redisPinger struct{ client *redis.Client }

func (p redisPinger) Ping(ctx context.Context) error {
	return p.client.Ping(ctx).Err()
}

// redisLogger routes go-redis internal messages into the JSON log.
type redisLogger struct{}

func (redisLogger) Printf(ctx context.Context, format string, v ...any) {
	slog.WarnContext(ctx, fmt.Sprintf(format, v...), "component", "go-redis")
}
