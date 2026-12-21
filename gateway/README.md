# gateway

Go service that receives GitHub pull-request webhooks, verifies the signature, filters events, dedupes by delivery ID and enqueues jobs to Redis Streams.

Built in tickets M1-02 to M1-05. See docs/02-spec.md and docs/04-plan-m1.md.

## Run and test

The gateway listens on port 8080 and reads `REDIS_URL`, `REDIS_PASSWORD` (used when the URL holds no password; empty for a Redis without one) and `WEBHOOK_SECRET` from the environment. If `WEBHOOK_SECRET` is empty it logs a warning and rejects every webhook.

- `GET /healthz`: 200 while the process is up.
- `GET /readyz`: 200 if Redis answers a PING, otherwise 503.
- Tracing (ticket M4-04): off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Then each webhook gets a `gateway.webhook` span with a child `gateway.enqueue`, the stream entry gets a `traceparent` field, and the log lines of the webhook carry `trace_id`. No delivery id, repository or body content in a span. See `tracing.go`.
- `GET /metrics` on **port 9100** only (`METRICS_ADDR`, `off` disables): Prometheus metrics, see docs/02-spec.md. Not published by Compose; reach it from another container as `gateway:9100`.
- `POST /webhooks/github`: 401 unless `X-Hub-Signature-256` matches the raw body; 413 if the body is over 25 MiB; 503 `busy` (with `Retry-After: 1`) if too many request bodies are being read at that moment (see the README, "Gateway limits"). Correctly signed requests then get 200 `ignored` for other events, other actions and drafts, 400 for a malformed payload or a missing required field (including `X-GitHub-Delivery`), and for a reviewable pull request 202 `queued` (one entry added to the `reviews:jobs` stream), 200 `duplicate` if the delivery ID was seen in the last 24 hours, or 503 if Redis cannot take the job within 2 seconds. The GitHub webhook content type must be `application/json`.

The dedupe key and the stream entry are written by one Lua script, so one is never stored without the other. This needs a single Redis server, not Redis Cluster.

Tests need a running Docker daemon (testcontainers-go starts Redis): `go test ./...`
