# 02 Spec: Milestones 1 and 2

Stage 2 of the AI SDLC: the behavior, contracts and acceptance criteria, written precisely enough to build and test against. Scope: gateway, queue and one worker, running locally in Docker Compose.

## Components

| Component | Tech | Responsibility |
|---|---|---|
| gateway | Go 1.23+, net/http, go-redis | Receive webhooks, verify, filter, dedupe, enqueue |
| queue | Redis 7 Streams | Durable job queue with consumer groups |
| worker | Python 3.12 | Consume jobs, fetch diff, review, post comment |

## Gateway behavior

### POST /webhooks/github

Headers used: X-GitHub-Event, X-GitHub-Delivery, X-Hub-Signature-256.

1. Read the raw request body bytes.
2. Verify X-Hub-Signature-256 as "sha256=" followed by the hex HMAC-SHA256 of the raw body using the configured webhook secret. Compare in constant time. A missing or wrong signature returns **401** and nothing is enqueued.
3. If X-GitHub-Event is not "pull_request", return **200** with body {"status":"ignored"}.
4. If the action is not one of opened, synchronize, reopened or ready_for_review, return **200** ignored.
5. If the pull request is a draft, return **200** ignored.
6. Malformed JSON or missing required fields returns **400**.
7. Dedupe: set the Redis key "dedupe:<delivery-id>" with SET NX and a 24 hour expiry. If the key already exists, return **200** with {"status":"duplicate"}.
8. Add a job to the stream "reviews:jobs" and return **202** with {"status":"queued"}.
9. If Redis is unavailable, return **503** and do not leave a dedupe key behind.
10. Memory limit: the body is read into memory before the sender is authenticated, so the memory held by bodies being read is capped. The cap is a constant, 128 MiB in total (large bodies, over 1 MiB, may use all but the last 8 MiB, so normal webhooks still get in). Each request reserves its declared Content-Length before any of the body is read, or 25 MiB if the length is not declared, and gives it back when the handler ends. A request that does not fit is refused at once, without reading its body, with **503**, `Retry-After: 1` and {"status":"busy"}; nothing is enqueued and no dedupe key is written. A declared length over 25 MiB returns **413** without reading the body. /healthz and /readyz take no part of the cap.

The gateway never calls GitHub or Claude. It must acknowledge the webhook quickly. Target: under 100 ms at the 95th percentile on a local machine.

### GET /healthz

Returns 200 when the process is up. GET /readyz returns 200 only if Redis answers a PING, otherwise 503.

### GET /metrics (metrics port only)

Prometheus text format, served on a port of its own (`METRICS_ADDR`, default `:9100`, `off` turns it off), never on port 8080 and never behind the Ingress. Compose does not publish it. Series: `reviewloop_gateway_webhooks_total{outcome}` with outcome one of accepted, duplicate, ignored, bad_signature, too_large, busy, invalid, enqueue_failed; `reviewloop_gateway_request_duration_seconds{route}` (webhook, healthz, readyz); `reviewloop_gateway_enqueue_duration_seconds`; `reviewloop_gateway_body_bytes_in_flight`; Go runtime and process series. Labels come from those fixed sets only: no repository, pull request, delivery id, signature or secret is ever a label. A failure in the metrics code or the metrics port never changes an answer on port 8080.

## Job contract

Stream entries have the field "payload", holding JSON, and, only when tracing is on (ticket M4-04), a second field "traceparent" with the W3C trace context of the gateway's span (`00-<32 hex>-<16 hex>-<2 hex>`). The worker reads it when present and ignores it when absent or malformed. The payload:

~~~
{
  "delivery_id": "uuid-from-header",
  "repo": "owner/name",
  "pr_number": 42,
  "head_sha": "40-char sha",
  "action": "opened",
  "enqueued_at": "2026-12-01T15:04:05Z",
  "installation_id": 98765
}
~~~

`installation_id` is optional (ticket M2-GA-1). The gateway copies `installation.id` from the webhook payload when the webhook was delivered to a GitHub App, and leaves the field out otherwise (a repository webhook has no installation). A webhook whose `installation` is present but has no positive integer `id` is rejected as malformed. The worker validates the field the same way (a positive integer, or absent; anything else makes the entry invalid). Without it, the worker asks GitHub for the repository's installation.

## Worker behavior

1. Join consumer group "reviewers" on "reviews:jobs" (create it if missing) and read with XREADGROUP.
2. Fetch the pull-request diff from the GitHub REST API. Every GitHub call uses an installation token of the GitHub App when GITHUB_APP_ID and its private key are set (ticket M2-GA-1; the app wins), and the token in GITHUB_TOKEN otherwise. A half-configured app stops the worker at startup. If the diff is larger than 200 KB, keep whole files until the cap is reached and record in the review that it was truncated.
3. Call the reviewer (see below) and validate the result against the review schema. If the result is not valid JSON for the schema, retry the call once. The Gemini reviewer may split the diff by file into several calls (ticket G-02); each has the one retry, all end by the job's deadline, and if some of them fail, the job fails and is retried while attempts remain, and on the last attempt yields a partial review that names the files not reviewed (ticket G-03).
4. Write one summary comment on the pull request, naming the reviewer and model and any files that were not reviewed, or only log it when REVIEW_DRY_RUN is "true" (the default). There is one such comment per pull request (ticket G-05, see below).
5. XACK the message only after the comment is posted, updated or logged, or the job is skipped (below).
6. On any failure, leave the message unacknowledged. A reclaim step (XAUTOCLAIM, idle over 60 seconds) redelivers it. After 3 delivery attempts the job is copied to the stream "reviews:dead" with the error text and then acknowledged.

### Worker and queue metrics (ticket M4-03)

The worker serves `/metrics` (Prometheus text format, nothing else) on `METRICS_ADDR` (default `:9101`, `off` turns it off; a port that cannot be opened is logged and the worker runs without it). It is not published by Compose and is not behind any Ingress. Series: `reviewloop_worker_jobs_total{result}` (done, skipped, retried, dead_lettered: one per attempt decided), `reviewloop_worker_job_duration_seconds`, `reviewloop_worker_reclaims_total`, `reviewloop_worker_external_calls_total{service,outcome}` and `reviewloop_worker_external_call_duration_seconds{service}` (service: github, gemini; outcome: ok, error), and the queue as read from Redis when scraped (cached 5 s): `reviewloop_queue_stream_length`, `reviewloop_queue_pending_entries`, `reviewloop_queue_unread_entries`, `reviewloop_queue_backlog_entries` (pending plus unread, the figure an autoscaler uses), `reviewloop_queue_oldest_pending_age_seconds` (from the entry ID), `reviewloop_dead_stream_length`, `reviewloop_queue_scrape_up` and `reviewloop_queue_scrape_errors_total`. A Redis error shows as `scrape_up 0` and an error count, never as an exception in a job or a scrape. No repository, pull request, delivery id, token, error text or diff is ever a label, and every update is guarded so a metrics bug cannot fail or delay a job. Claude calls are not timed yet.

### One comment per pull request (ticket G-05)

In a live run, before the diff fetch and the review, the worker looks for the comment it already has: of the comments by the token's own account (GET /user) whose first line is this pull request's hidden marker `<!-- reviewloop:v1 repo=<owner/name> pr=<n> head=<sha> -->`, the one with the highest ID.

- None: post a new comment.
- Its marker names the job's head commit: nothing is done and the job is acknowledged.
- It names another commit, and the pull request's current head (GET /repos/{repo}/pulls/{n}) is not the job's: the job is stale; nothing is done and it is acknowledged.
- Otherwise: review, then replace the whole body with PATCH /repos/{repo}/issues/comments/{id}. A 404 means the comment is gone: post a new one. Any other failure fails the job.

A failed lookup fails the job. The update, and the post after a 404, share one 10 second budget, so a job still ends before the 60 second reclaim. Dry run writes nothing.

### Reviewer interface

One function: review(diff_text, metadata) returning a review result. Three implementations (the third was added by ticket G-01):

- **StubReviewer**: returns a fixed result. Used when ANTHROPIC_API_KEY is not set and in tests.
- **ClaudeReviewer**: calls the Anthropic Messages API with a prompt asking for JSON only.
- **GeminiReviewer**: calls the Google Gemini API (`generateContent`) with the same prompt and the same schema check. Chosen with REVIEW_PROVIDER=gemini.

### Review schema

~~~
{
  "summary": "string, at most 600 characters",
  "truncated": false,
  "findings": [
    {
      "file": "path/in/repo.py",
      "line": 17,
      "severity": "info | warning | error",
      "comment": "string, at most 400 characters"
    }
  ]
}
~~~

## Configuration (environment variables)

| Variable | Used by | Meaning |
|---|---|---|
| WEBHOOK_SECRET | gateway | Shared HMAC secret |
| REDIS_URL | both | Redis connection URL |
| REDIS_PASSWORD | both, and compose Redis | Redis password, required by Docker Compose. The gateway and worker use it as written when REDIS_URL holds no password |
| GITHUB_TOKEN | worker | Token with pull-request read and comment access. Used only when no GitHub App is configured |
| GITHUB_APP_ID | worker | The GitHub App's ID. With the key below, the worker authenticates as the app |
| GITHUB_APP_PRIVATE_KEY_PATH | compose, for the worker | Host path of the app's .pem file. Not an environment variable of any container: compose mounts the file read-only at /run/secrets/github-app.pem in the worker only. Empty mounts an empty placeholder (no key) |
| GITHUB_APP_CLIENT_ID, GITHUB_APP_CLIENT_SECRET, SESSION_SECRET, DASHBOARD_ALLOWED_LOGINS | api (ticket M2-GA-2) | Dashboard login (M2-GA-2): the api reads them; no other service may get them |
| ANTHROPIC_API_KEY | worker | Optional. Stub reviewer is used if unset |
| REVIEW_PROVIDER | worker | Optional: stub, claude or gemini. Unset: Claude if ANTHROPIC_API_KEY is set, otherwise the stub. An unknown value, or a provider without its key, stops the worker at startup |
| GEMINI_API_KEY | worker | Optional. Needed for REVIEW_PROVIDER=gemini. The free tier may use prompts to improve Google products |
| GEMINI_MODEL | worker | Optional. Overrides the default Gemini model |
| REVIEW_DRY_RUN | worker | "true" by default. Set "false" to post comments |
| OTEL_EXPORTER_OTLP_ENDPOINT | both | Optional (ticket M4-04). An OTLP/HTTP collector address, such as http://otel-collector:4318. Empty or unset: tracing is off and nothing is sent. Spans hold fixed names only (gateway.webhook, gateway.enqueue, worker.job, worker.external_call with peer.service github or gemini, and reviewloop.outcome), never a repository, pull request, delivery id, token or diff; the trace id is added to log lines. Spans wait in a bounded queue (512) and are exported with a 2 s timeout in the background, then dropped: a collector that is down never fails or delays a request or job |

## Non-functional requirements

- Structured JSON logs. Every log line for a job carries delivery_id.
- No secrets in logs or in the repo.
- docker compose up starts everything. A second command runs the smoke test.
- Automated tests run in CI on every push.

## Acceptance criteria

1. A correctly signed pull_request webhook returns 202 and creates exactly one stream entry.
2. A wrong or missing signature returns 401 and creates no entry.
3. The same delivery ID sent twice creates one entry and the second response is "duplicate".
4. Non-pull_request events, ignored actions and draft pull requests return 200 and create no entry.
5. With Redis stopped, the webhook returns 503.
6. The worker processes a queued job end to end with the stub reviewer and logs the review in dry-run mode.
7. Killing the worker mid-job does not lose the job: it is redelivered and completed.
8. A job that always fails is moved to "reviews:dead" after 3 attempts.
9. The smoke test sends a recorded signed webhook and observes the review log line within 30 seconds.

# Milestone 2: records, API and dashboard

Added to the above. Design: [06-plan-m2.md](06-plan-m2.md). The API's JSON shapes, limits and errors: [worker/README.md](../worker/README.md#api). GitHub App authentication and the dashboard login are built (M2-GA-1, M2-GA-2); registering the app is the owner's step ([07-github-app-todo.md](07-github-app-todo.md)).

## Components

| Component | Tech | Responsibility |
|---|---|---|
| postgres | PostgreSQL 17 | Store jobs, reviews and findings |
| api | Python standard library HTTP server (worker image) | Read-only API over the records, port 8081 |
| dashboard | React, TypeScript, nginx | Web page on port 3000; forwards /api to the API |

All ports are published on 127.0.0.1 only.

## Behavior

- The worker and the API apply the migrations at startup, in the background. A database that is down never delays or fails a job.
- After an attempt's outcome is decided (acknowledged, dead-lettered or failed), the worker writes one job row per delivery ID (status retrying, completed, skipped or dead) and at most one review with its findings. A record can be lost. The diff is not stored, and token-like strings in stored text are replaced (a safeguard, not a guarantee).
- GET /api/reviews, GET /api/reviews/{id} and GET /api/stats require "Authorization: Bearer <DASHBOARD_TOKEN>". An empty token, or one starting "change-me", refuses every /api request. GET /healthz needs no token.
- The dashboard asks for the token, lists jobs, shows a job's review and simple statistics, and renders all review text as text only.

## Configuration

| Variable | Used by | Meaning |
|---|---|---|
| POSTGRES_PASSWORD | postgres, worker, api | Required by Docker Compose |
| POSTGRES_HOST, POSTGRES_PORT | worker, api | Optional. Default postgres and 5432 |
| POSTGRES_USER, POSTGRES_DB | postgres, worker, api | Optional. Default reviewloop |
| DASHBOARD_TOKEN | api | Token of the API, typed into the dashboard |

## Acceptance criteria

The criteria of tickets M2-01 to M2-05 in [03-tickets.md](03-tickets.md).
