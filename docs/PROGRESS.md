# Progress log

Running log of what each Milestone 1 ticket did, decisions made, and anything left over. One entry per merged ticket, oldest first.

## M1-01: Repo scaffold and Docker Compose skeleton

- Added `gateway/` and `worker/` folders, each with a short README and a placeholder Alpine Dockerfile (`sleep infinity`) that will be replaced by the real multi-stage builds in M1-02 and M1-06.
- Added `docker-compose.yml` with three services: `redis` (redis:7-alpine, `redis-cli ping` health check), `gateway` and `worker` (both build from their folder, depend on redis being healthy, read optional `.env` via `env_file.required: false`).
- Added `.env.example` listing every variable from docs/02-spec.md (`WEBHOOK_SECRET`, `REDIS_URL`, `GITHUB_TOKEN`, `ANTHROPIC_API_KEY`, `REVIEW_DRY_RUN`), no real secrets. `.gitignore` already excludes `.env`.
- Test written first: `scripts/test-scaffold.sh` checks the required scaffold files exist, validates `docker compose config`, runs `docker compose up -d --build`, polls each of the three services until it reports `running` (and `healthy` where a health check is defined) within 60 seconds, then tears down. This is the ticket's "done when" check, automated.
- Decision: `docker-compose.yml` requires Docker Compose 2.24+ for the `env_file: required: false` key; noted in a comment at the top of the file since the spec/plan didn't pin a Compose version.
- Verified manually: `bash scripts/test-scaffold.sh` passes — redis reports `running (healthy)`, gateway and worker report `running`, then `docker compose down` leaves no containers behind.
- Nothing left open for this ticket. Gateway and worker Dockerfiles are intentionally placeholders; M1-02 and M1-06 replace them with real builds.

## M1-02: Gateway health, readiness and webhook skeleton

- Added the Go module in `gateway/` (net/http, go-redis v9.24.1): `GET /healthz` (200), `GET /readyz` (Redis PING with a 1 second timeout, 200 or 503) and `POST /webhooks/github` (501). JSON logs via `log/slog`, including go-redis internal messages. The webhook log line carries `delivery_id`.
- Replaced the placeholder `gateway/Dockerfile` with a multi-stage static build on `alpine:3.22` running as UID 10001. Added a compose health check using `wget` against `/healthz`.
- Tests: table-driven route tests, readiness against a testcontainers-go Redis (running, then stopped), readiness timeout against an unresponsive server, and rejection of bad `REDIS_URL` values without echoing the password.
- Decision: go-redis 9.24.1 and testcontainers-go 0.45.0 require Go 1.26, so `go.mod` says `go 1.26.0` and the image builds with `golang:1.26-alpine`. This satisfies the spec's "1.23+". M1-11 should take the Go version from `gateway/go.mod`, not the "Go 1.23" in docs/04-plan-m1.md.
- Decision: the compose health check is liveness only, so a Redis outage shows on `/readyz` and does not mark the gateway unhealthy.
- Decision: the listen port is fixed at 8080 (the spec lists no port variable). The gateway exits at startup if `REDIS_URL` is empty or invalid; compose supplies a default. `WEBHOOK_SECRET` is not read yet.
- Verified: `go vet ./...` and `go test -count=1 ./...` pass on local Go 1.27.4; `bash scripts/test-scaffold.sh` passes with the gateway `healthy`.
- Verified "done when" on the compose stack from a clean clone with no `.env`: `/healthz` 200; `/readyz` 200 with Redis running, 503 after `docker compose stop redis` (about 1.0 s), 200 after starting it again; webhook 501; container runs as UID 10001.
- Left: AC 5 (webhook returns 503 with Redis stopped) is not met yet, because this ticket specifies a 501 stub. M1-05 completes it.

## M1-03: Gateway HMAC signature verification

- Added `gateway/signature.go`: `verifySignature` (HMAC-SHA256 of the raw body, `sha256=` prefix, compared with `hmac.Equal`) and `webhookSecret`, which reads `WEBHOOK_SECRET` and logs a warning at startup if it is empty.
- `POST /webhooks/github` now reads the raw body with a size limit and verifies it before anything else. A missing, malformed or wrong signature returns 401 `{"status":"unauthorized"}`. Correctly signed requests still return 501 until M1-04 and M1-05. Log lines carry `delivery_id` and never the secret or signature.
- Decision: an empty `WEBHOOK_SECRET` rejects every webhook with 401, including one signed with an empty key. The gateway still starts and stays healthy, so compose works with no `.env`.
- Decision: the body limit is 25 MiB (26,214,400 bytes), following GitHub's 25 MB payload cap. A larger body returns 413, even if unsigned, because it cannot be verified without reading all of it. A body that fails to read returns 400. The spec names neither status.
- Decision: the limit is per request. Concurrent requests are not capped, so many large unauthenticated uploads at once could still use a lot of memory; this is outside the ticket.
- Tests: table-driven unit tests for `verifySignature` (including GitHub's documented example value) and for the handler: valid, wrong, missing, malformed, altered body, empty secret, body limit, read error, startup warning, and no secret or signature in logs.
- Verified: `go vet ./...`, `go test -count=1 ./...` and `go test -count=1 -race ./...` pass on local Go 1.27.4; `bash scripts/test-scaffold.sh` passes.
- Verified on the compose stack from a clean clone of the branch: with no `.env`, all services start, the startup warning is logged and webhooks get 401. With a throwaway `.env`, a valid signature got 501; wrong, missing, malformed and altered-body cases got 401; a body one byte over the limit got 413.
- Not verified: a real delivery from GitHub, and a near-limit upload over a slow network against the existing 10 second read timeout.
- Left: AC 2 is covered for the status code; "creates no entry" holds because nothing enqueues yet, and M1-05 should test it against Redis.
