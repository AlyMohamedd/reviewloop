# 03 Tickets: Milestone 1

Stage 3 of the AI SDLC: the spec split into small, reviewable pieces of work. Each ticket maps to the acceptance criteria (AC) in [02-spec.md](02-spec.md).

| ID | Ticket | Depends on | Covers |
|---|---|---|---|
| M1-01 | Repo scaffold and Docker Compose skeleton | none | foundation |
| M1-02 | Gateway: health, readiness and webhook endpoint skeleton | M1-01 | AC 5 |
| M1-03 | Gateway: HMAC signature verification | M1-02 | AC 2 |
| M1-04 | Gateway: event filtering and job mapping | M1-03 | AC 4 |
| M1-05 | Gateway: idempotent enqueue to Redis Streams | M1-04 | AC 1, 3, 5 |
| M1-06 | Worker: consumer loop, ack, reclaim and dead-letter | M1-01 | AC 7, 8 |
| M1-07 | Worker: diff fetcher with size cap | M1-06 | AC 6 |
| M1-08 | Worker: reviewer interface, stub and Claude implementation | M1-07 | AC 6 |
| M1-09 | Worker: comment poster with dry-run default | M1-08 | AC 6 |
| M1-10 | End-to-end smoke test and fixtures | M1-05, M1-09 | AC 9 |
| M1-11 | CI: build and test on every push | M1-03, M1-06 | non-functional |
| M1-12 | README run guide and demo | M1-10 | done criteria |

## Ticket details

### M1-01 Repo scaffold and Docker Compose skeleton
Create folders gateway/, worker/, scripts/ and a docker-compose.yml with redis, gateway and worker services, health checks and a shared env file template (.env.example, no real secrets).
- Done when: docker compose up starts all three containers and they report healthy or running.

### M1-02 Gateway skeleton
Go module (net/http and go-redis) with GET /healthz, GET /readyz (Redis PING) and a POST /webhooks/github that returns 501 for now.
- Done when: /healthz returns 200, /readyz returns 503 with Redis stopped and 200 with it running.

### M1-03 HMAC verification
Verify X-Hub-Signature-256 against the raw body, constant-time compare.
- Done when: unit tests cover a valid signature, a wrong signature, a missing header, a malformed header and a body altered after signing. Bad cases return 401.

### M1-04 Event filtering and job mapping
Ignore non-pull_request events, ignored actions and drafts. Map a valid payload to the job contract. Return 400 for malformed payloads.
- Done when: table-driven tests cover each filter outcome using recorded GitHub payload fixtures.

### M1-05 Idempotent enqueue
SET NX dedupe key with 24 hour expiry, then XADD to reviews:jobs. If XADD fails, remove the dedupe key and return 503.
- Done when: integration tests (testcontainers-go Redis) show one entry for a repeated delivery ID, and 503 with Redis down and no dedupe key left behind.

### M1-06 Worker consumer loop
XREADGROUP loop, XACK after success, XAUTOCLAIM for messages idle over 60 seconds, dead-letter after 3 attempts with the error text.
- Done when: tests show a killed worker's job is redelivered and an always-failing job reaches reviews:dead after 3 attempts.

### M1-07 Diff fetcher
Fetch the pull-request diff with the GitHub REST API. Enforce the 200 KB cap by keeping whole files and flagging truncation. Handle 404 and rate-limit responses as retryable errors.
- Done when: tests with a mocked HTTP server cover normal, truncated, 404 and rate-limited cases.

### M1-08 Reviewer interface
review(diff_text, metadata) with StubReviewer and ClaudeReviewer. Validate output against the review schema. Retry once on invalid JSON.
- Done when: schema validation tests pass, the stub is used when ANTHROPIC_API_KEY is unset, and the Claude call is covered by a mocked client test.

### M1-09 Comment poster
Post one summary comment. Default REVIEW_DRY_RUN=true logs the comment instead.
- Done when: dry-run logs the comment body and makes no POST, and the live path is covered by a mocked HTTP test.

### M1-10 End-to-end smoke test
A script that computes the signature for a recorded payload, sends it to the running gateway and waits for the worker's review log line.
- Done when: docker compose up followed by the script passes within 30 seconds.

### M1-11 CI
GitHub Actions workflow that runs gateway tests and worker tests on every push and pull request.
- Done when: the workflow is green on main.

### M1-12 README run guide
Add clone, configure, run, test and demo steps, plus a short architecture note.
- Done when: a fresh clone can follow the README to a passing smoke test.
