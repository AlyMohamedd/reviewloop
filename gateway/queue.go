package main

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	jobStream    = "reviews:jobs"
	dedupePrefix = "dedupe:"
	dedupeTTL    = 24 * time.Hour

	// enqueueTimeout bounds the whole enqueue, so that an unreachable Redis
	// yields a 503 well within GitHub's 10 second delivery timeout.
	enqueueTimeout = 2 * time.Second
)

// enqueueScript runs SET NX EX and then XADD as one atomic step. If XADD fails
// it removes the dedupe key it just set. Doing this inside Redis means that a
// lost connection, a timeout or a gateway crash cannot separate the key from its
// job. Redis does not roll scripts back, hence pcall and the explicit DEL.
//
// KEYS: dedupe key, job stream. ARGV: expiry in seconds, job payload, and a
// W3C traceparent ("" when tracing is off: the entry then has only its payload).
// Returns 1 if the job was added and 0 if the dedupe key already existed.
var enqueueScript = redis.NewScript(`
if not redis.call('SET', KEYS[1], '1', 'NX', 'EX', ARGV[1]) then
  return 0
end
local added
if ARGV[3] ~= '' then
  added = redis.pcall('XADD', KEYS[2], '*', 'payload', ARGV[2], 'traceparent', ARGV[3])
else
  added = redis.pcall('XADD', KEYS[2], '*', 'payload', ARGV[2])
end
if type(added) == 'table' and added.err then
  redis.call('DEL', KEYS[1])
  return added
end
return 1
`)

type enqueuer interface {
	// Enqueue adds j to the job stream unless its delivery ID has been seen
	// before, and reports whether it did.
	Enqueue(ctx context.Context, j job) (queued bool, err error)
}

// redisQueue is the Redis Streams job queue.
type redisQueue struct{ client *redis.Client }

func (q redisQueue) Enqueue(ctx context.Context, j job) (bool, error) {
	payload, err := json.Marshal(j)
	if err != nil {
		return false, fmt.Errorf("encode job: %w", err)
	}
	added, err := enqueueScript.Run(ctx, q.client,
		[]string{dedupePrefix + j.DeliveryID, jobStream},
		int(dedupeTTL.Seconds()), payload, traceparentOf(ctx)).Int()
	if err != nil {
		return false, fmt.Errorf("enqueue job: %w", err)
	}
	return added == 1, nil
}
