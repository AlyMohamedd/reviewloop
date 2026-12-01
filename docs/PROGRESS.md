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

## M1-04: Gateway event filtering and job mapping

- Added `gateway/events.go`: the `job` struct (JSON names from the spec's job contract) and `mapEvent`, which filters in the spec's order (event type, action, draft, required fields). It runs only after the signature passes.
- `POST /webhooks/github` now returns 200 `{"status":"ignored"}` for non-`pull_request` events, other actions and drafts, and 400 `{"status":"bad_request"}` for malformed JSON or missing or invalid required fields. A reviewable pull request still returns 501 until M1-05, so nothing is reported as queued before it is. The job is built and logged, not enqueued.
- Decision: a missing `X-GitHub-Delivery` header returns 400, because the job and dedupe key need it. It is checked with the other required fields, so ignored events without it still get 200. Any non-empty value is accepted; the UUID format is not enforced.
- Decision: a missing `X-GitHub-Event` header is "not pull_request" and returns 200 ignored. Other events are not parsed, so a non-JSON body on them is also ignored.
- Decision: a `pull_request` payload with a missing or empty `action` returns 400, not ignored. An ignored action or a draft returns 200 even if other fields are missing. An absent `draft` field counts as not a draft, since the job contract does not include it. A field of the wrong JSON type that the gateway reads returns 400 even if the event would otherwise be ignored.
- Decision: required fields are `repository.full_name` (the base repository, also for forks) as `owner/name` using only letters, digits, `_`, `.` and `-`, with no `.` or `..` part; a positive integer `pull_request.number`; and a 40 hex character `pull_request.head.sha`. `enqueued_at` is UTC RFC 3339 to the second, stamped at mapping time.
- Decision: only the `application/json` webhook content type is supported. A form-encoded delivery of a `pull_request` event returns 400.
- Fixtures: `gateway/testdata/*.json` are hand-built to resemble GitHub `pull_request`, `ping` and `push` payloads, with only fictitious data. They are **not** recorded from GitHub (no recorded payloads were available) and are trimmed, so the ticket's "recorded GitHub payload fixtures" is met only in this substitute form.
- Tests: table-driven handler tests for each filter outcome and status code, job mapping for the four accepted actions, and the exact job JSON. The M1-03 signature tests now expect 200 ignored for authentic requests that send no event header.
- Verified: `go vet ./...`, `go test -count=1 ./...` and `go test -count=1 -race ./...` pass on local Go 1.27.4; `bash scripts/test-scaffold.sh` passes.
- Verified on the compose stack from a clean clone of the branch: with no `.env`, a signed-with-a-guess webhook got 401. With a throwaway `.env`, every fixture and the malformed, missing-field, missing-delivery and wrong-signature cases got the expected status, Redis held no keys, and the secret did not appear in gateway logs.
- Not verified: behavior against real GitHub payloads or a real delivery.
- Left: AC 4 is covered for status codes; "creates no entry" holds because nothing enqueues yet, and M1-05 should test it against Redis.

## M1-05: Gateway idempotent enqueue to Redis Streams

- Added `gateway/queue.go`: `redisQueue.Enqueue` sets `dedupe:<delivery-id>` with SET NX and a 24 hour expiry, then XADDs the job as the single `payload` field of `reviews:jobs`. A reviewable pull request now gets 202 `queued`, a repeated delivery ID 200 `duplicate`, and a Redis failure 503 `unavailable`.
- Decision: SET NX and XADD run in one Lua script, which DELs the key if XADD fails. Separate commands would need a client-side DEL that cannot run if Redis becomes unreachable or the gateway dies in between. With the script there is no client-side cleanup, so no cleanup context is needed.
- Decision: if Redis runs the script but the reply is lost or arrives after the timeout, the gateway returns 503 although the key and the job both exist. A redelivery then gets `duplicate`, and the job is queued exactly once. We read the spec's "do not leave a dedupe key behind" as "never a key without its job"; deleting the key here would allow a double review.
- Decision: the enqueue has a 2 second deadline derived from the request context. go-redis command retries are off, because a retry after a lost reply would answer `duplicate` for a job this request queued. Dialing is one attempt of at most 1 second. These apply to the whole client and override the matching `REDIS_URL` parameters.
- Decision: the two keys hash to different slots, so the script does not work on Redis Cluster. Milestone 1 runs a single server.
- Tests: handler outcomes with a fake queue, and testcontainers-go Redis tests for the job payload and TTL, repeated and concurrent delivery IDs, no writes for rejected or ignored webhooks, XADD failure (stream key of the wrong type), writes refused at the memory limit, cancelled request, lost reply (TCP proxy, script cached and not), Redis stopped then restarted, and an unresponsive Redis. Removing the DEL, enabling retries or removing the deadline each made a test fail.
- Verified: `go vet ./...`, `go test -count=1 ./...`, `go test -count=1 -race ./...` and `go test -count=5 -run Enqueue ./...` pass on local Go 1.27.4; `bash scripts/test-scaffold.sh` passes. `go.mod` needed no change.
- Verified on the compose stack from a clean clone of the branch with a throwaway `.env` (deleted afterwards), using signed requests: AC 1 (202, one entry, TTL about 24 hours), AC 3 (200 `duplicate`, still one entry), AC 5 (60 of 60 requests got 503 with Redis stopped; the same delivery ID got 202 after restart, so no key was left). A wrong signature got 401 and added nothing. With Redis paused the 503 took about 2.0 s, and after unpausing the key and one entry existed, as described above. The secret did not appear in gateway logs.
- Latency from the Windows host to the published port, sequential requests: queued with a new connection each, n=500, median 7.5 ms, p95 25.1 ms, max 32.3 ms; duplicate, p95 25.2 ms; both within the 100 ms p95 target. Over one keep-alive connection, p95 47.9 ms (median 44.0 ms); the likely cause is the Python test client's packet timing, which was not confirmed. The first request after startup took 134 ms. With Redis stopped, 503 took about 1.0 s (p95 1.03 s), well inside GitHub's 10 second limit.
- Not verified: latency under concurrent load, and a real delivery from GitHub.
- Left: GitHub does not automatically redeliver a failed delivery, so a job refused with 503 needs a manual or API redelivery. The compose Redis has no volume or append-only file, so a Redis crash or container removal can lose queued jobs and dedupe keys. The stream is not trimmed.

## M1-06: Worker consumer loop, ack, reclaim and dead-letter

- Added the Python worker: `consumer.py` (group, XREADGROUP, XACK, XAUTOCLAIM, dead-letter), `jobs.py` (job contract), `logs.py` (JSON logs, redaction), `handler.py` (the seam for M1-07 to M1-09) and `main.py`. Replaced the placeholder Dockerfile with a two-stage `python:3.12-slim` build running as UID 10001. `requirements.txt` pins the five CLAUDE.md dependencies; their transitive dependencies are not pinned.
- Decision: the handler only logs the job for now, so until M1-07 to M1-09 land, valid jobs are **acknowledged without being reviewed**. A handler returns to acknowledge and raises to fail.
- Decision: the group is created with `MKSTREAM` from ID `0`, so jobs queued before the first start are processed; `BUSYGROUP` is ignored. The group is checked again after any error, which covers `NOGROUP`. If only the group is lost while the stream survives, already acknowledged entries are processed again.
- Decision: one message at a time. Each cycle reclaims at most one stale entry (keeping the XAUTOCLAIM cursor) and reads at most one new one, so neither starves the other. The 60 second idle time is a constructor argument, not an environment variable.
- Decision: an attempt is one delivery as counted by Redis. A failure on delivery 3 is dead-lettered at once. A job delivered more than 3 times (it crashed or hung the process, or its dead-letter write failed) is dead-lettered without running, with an "attempt limit reached" error plus the last error if this process saw one. A delivery whose reply is lost, or a worker stopped mid-job, also uses up an attempt.
- Decision: `reviews:dead` entries have `payload` (original bytes; empty if the entry had none) and `error`. A Lua script does XADD then XACK, so a failed XADD leaves the job pending, and it skips entries that are no longer pending.
- Decision: malformed payloads count as ordinary failures (3 attempts, then dead), following the spec. Their log lines use the payload's `delivery_id` if readable, otherwise `unknown`.
- Decision: SIGTERM or SIGINT finishes the current job, then exits. A job outlasting Docker's 10 second stop grace is killed and redelivered. Compose now sets `restart: unless-stopped` on the worker so a crashed process comes back.
- Decision: Redis errors are retried with backoff from 0.5 to 5 seconds; redis-py's own command retries are off so that they cannot add deliveries.
- Decision: error text and log values are redacted (configured secrets, the Redis password, GitHub and Anthropic key shapes, authorization headers, URL credentials) and errors are capped at 1000 characters. Redaction is best effort. The dead-letter `payload` is stored unchanged.
- Tests (pytest, real Redis from `TEST_REDIS_URL` or a throwaway `redis:7-alpine` container): "done when" is covered by a real worker process killed mid-job whose job a second process completes, an always-failing job reaching `reviews:dead` after exactly 3 attempts, and a job that exits the process 3 times and is not run a fourth time. Also malformed payloads, lost group and stream, outages through a TCP proxy, atomic dead-letter, redaction, log fields and shutdown. The tests delete `reviews:jobs` and `reviews:dead`, so `TEST_REDIS_URL` must be disposable.
- For M1-11: run `pytest` in `worker/` with `TEST_REDIS_URL` pointing at a Redis service container.
- Verified: on Windows, Python 3.12.10, 93 passed and 1 skipped (SIGTERM to another process), repeated runs; in a `python:3.12-slim` Linux container with `TEST_REDIS_URL`, 94 passed. `bash scripts/test-scaffold.sh` passes from a clean clone with no `.env`.
- Verified on the compose stack from a clean clone, with the real 60 second idle time: a job held by a SIGKILLed worker container was redelivered about 60 seconds after delivery and completed on attempt 2; a malformed job reached `reviews:dead` on attempt 3 and nothing stayed pending; the worker kept running through a Redis restart and a Redis container recreated with empty data (group recreated); `docker compose stop worker` took about 2 seconds with exit code 0; the container runs as UID 10001; a signed fixture webhook (throwaway `.env`, deleted) went through the gateway and was completed by the worker.
- Not verified: Docker actually restarting a crashed worker container (only the policy was inspected), and behavior with several workers on the compose stack.
- Left: nothing refreshes a job's idle time while it runs. With more than one worker, a job running over 60 seconds can be run twice, or dead-lettered by another worker while still running, so M1-07 to M1-09 should keep their timeouts well inside that. If the acknowledgement fails after a successful job, the job runs again (once M1-09 posts comments, that can duplicate one), or is dead-lettered if that was attempt 3. Dead-lettered and acknowledged entries stay in `reviews:jobs`, which is not trimmed.

## M1-07: Worker diff fetcher with size cap

### IMPORTANT: the default setup reviews a built-in sample diff (read before M1-08, M1-09, M1-10, M1-12)

- When `REVIEW_DRY_RUN` is true **and** `GITHUB_TOKEN` is empty (the compose default), the worker **does not call GitHub**. It logs a WARNING and uses the made-up one-file diff in `worker/sample_diff.py`. This lets M1-10 get a review log line from a fictitious recorded payload with no GitHub access (AC 6 and AC 9), without a new feature flag or variable.
- "Dry run" here means `REVIEW_DRY_RUN` is unset, empty or `true` (any case, surrounding spaces ignored). Any other value, including a typo, fetches from GitHub. A non-empty token always fetches, in dry run too. A failed fetch never falls back to the sample.
- The result carries `sample=True` and the "diff ready" log line shows it. M1-08 and M1-09 should keep a sample review identifiable.
- M1-10: the smoke test with a fictitious payload only works without a token. With a real token in `.env` the fetch returns 404 and the job is dead-lettered.
- M1-09: this ticket only decides the diff source. It does not decide when to post. A live run must never post a review of the sample, which holds today because the sample is never used in live mode.

### Done, decisions and checks

- Added `worker/diff_fetcher.py`: `fetch_diff` calls `GET https://api.github.com/repos/{owner}/{name}/pulls/{number}` with `Accept: application/vnd.github.diff` and returns text, `truncated`, file count and omitted file count. `handler.py` now gets the diff and logs sizes only (never the content). There is still no reviewer, so valid jobs are acknowledged without being reviewed.
- Decision: 200 KB is 204,800 bytes of the decompressed response, counted before UTF-8 decoding (invalid bytes become U+FFFD). A diff of exactly that size is kept whole.
- Decision: files are taken in GitHub's order while they still fit. A file that does not fit is **skipped and later, smaller files are still included**, so one large lockfile does not empty the review. Any skipped file sets `truncated`. If nothing fits, the text is empty and `truncated` is true; M1-08 must handle that.
- Decision: the response is streamed, holding at most the cap plus one file buffer of the same size and a read chunk. Reading stops after 10 MiB; the unfinished file is dropped, and `omitted_files` is then a lower bound.
- Decision: timeouts are 5 s to connect, 10 s per read and a 20 s deadline checked between reads, so about 30 s at worst, inside the 60 s reclaim idle time. DNS lookup and a server trickling the response headers are not bounded by the deadline. M1-08 and M1-09 share the remaining time.
- Decision: every failure raises and is retried by the queue; the fetcher never sleeps or retries. This covers any status other than 200 (404, 401, 403, 406, 429, 5xx), network errors, timeouts, cut-off responses and a 200 that is not a diff. 429, and 403 with `retry-after` or `x-ratelimit-remaining: 0`, raise `RateLimited`; those headers are logged and put in the error text. A 403 without them is an ordinary failure.
- Decision: redirects are not followed at all, so the token only goes to the API URL. A renamed repository answering 3xx therefore fails.
- Decision: repository name and PR number are validated before the URL is built. A token containing spaces or non-printable characters is rejected without being echoed. netrc credentials are never used. Proxy environment variables still apply. In live mode with no token the request is sent unauthenticated.
- Decision: pinned `urllib3==2.8.0` in `requirements.txt` (already installed as a requests dependency) because the fetcher calls `read1`.
- Tests: mock HTTP server on 127.0.0.1 for normal, chunked, gzip, truncated, 404, rate-limited, other statuses, redirects, timeouts and token handling; handler tests for the sample/real choice and for failures reaching `reviews:dead` after 3 attempts. An autouse fixture clears `GITHUB_TOKEN`, `ANTHROPIC_API_KEY`, `REVIEW_DRY_RUN` and `NETRC` so tests cannot use real credentials.
- Left: the diff is the pull request's current one, which may be newer than the job's `head_sha`. GitHub refuses very large diffs (expected as 406), and such a job is dead-lettered; there is no fallback to the files API. Rate limits longer than the roughly two minutes covered by 3 attempts dead-letter the job.
