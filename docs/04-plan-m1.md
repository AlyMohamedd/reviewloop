# 04 Plan: Milestone 1

Stage 4 of the AI SDLC: a step-by-step plan for each ticket, reviewed before any code is written. Work one ticket at a time, in the order below, each on its own branch and pull request.

## Build order

M1-01, then two tracks that can run in parallel, then they join:

~~~
M1-01 --> M1-02 --> M1-03 --> M1-04 --> M1-05 --+
   |                                             +--> M1-10 --> M1-12
   +------> M1-06 --> M1-07 --> M1-08 --> M1-09 -+
M1-11 (CI) after M1-03 and M1-06
~~~

## Working rules

- Write the failing test first, then the code, then refactor.
- One ticket per branch and pull request. The pull request description links the ticket and lists which acceptance criteria it satisfies.
- When using an AI assistant, give it the ticket, the matching spec section and this plan, and review every change before merging.
- Never commit secrets. Use .env.example for variable names only.

## Plans by ticket

### M1-01 Scaffold and Compose
1. Create gateway/, worker/ and scripts/ with a short README in each.
2. Write docker-compose.yml: redis:7 with a redis-cli ping health check, plus gateway and worker services that build from their folders.
3. Add .env.example with every variable from the spec and a .gitignore that excludes .env.
4. Verify: docker compose config is valid and redis becomes healthy.

### M1-02 Gateway skeleton
1. Create a Go module (Go 1.23+) in gateway/ using net/http and the go-redis v9 client.
2. Add /healthz and /readyz. Readiness runs a Redis PING with a short timeout.
3. Add the webhook controller returning 501.
4. Dockerfile: multi-stage build that produces a static binary and runs it as a non-root user in a minimal image.
5. Tests: readiness with Redis up and down.

### M1-03 HMAC verification
1. Read the raw body with io.ReadAll and verify it before any JSON decoding.
2. Implement verify(secret, body, header) using crypto/hmac, crypto/sha256 and hmac.Equal for the constant-time compare.
3. Return 401 before any parsing on failure.
4. Tests: the five cases from the ticket.

### M1-04 Filtering and mapping
1. Parse only after the signature passes.
2. Implement the filter order from the spec: event type, action, draft, required fields.
3. Add recorded payload fixtures under gateway/testdata (remove any real personal data).
4. Table-driven tests for each outcome and status code.

### M1-05 Idempotent enqueue
1. Add a QueueClient with enqueue(job) using SET NX EX then XADD.
2. On XADD failure, delete the dedupe key and surface 503.
3. Integration tests with a testcontainers-go Redis: duplicate delivery, Redis down, normal path.

### M1-06 Worker loop
1. Create the consumer group if it does not exist (ignore the BUSYGROUP error).
2. Loop: XREADGROUP with a block timeout, process, XACK.
3. Each cycle also runs XAUTOCLAIM for entries idle over 60 seconds and checks the delivery count.
4. At 3 attempts, XADD to reviews:dead with the error text, then XACK.
5. Tests: simulate a crash by not acking; use a handler that always raises.

### M1-07 Diff fetcher
1. Use the GitHub REST API with the Accept header for the diff media type.
2. Split the diff by file, keep whole files until 200 KB, and set truncated when files were dropped.
3. Treat 404 and rate limiting as retryable. Respect the retry-after header in logs.
4. Tests with a local mock HTTP server.

### M1-08 Reviewer
1. Define the review result dataclass and the JSON schema from the spec.
2. Implement StubReviewer with a deterministic result.
3. Implement ClaudeReviewer: a system prompt that asks for JSON only and limits field sizes, then parse and validate. Retry once with a short repair instruction if validation fails.
4. Choose the implementation at startup from ANTHROPIC_API_KEY.
5. Tests: valid output, invalid output then valid, invalid twice (job fails and retries through the queue).

### M1-09 Comment poster
1. Format the review as a Markdown summary with a findings list.
2. If REVIEW_DRY_RUN is "true", log the body and skip the POST.
3. Otherwise POST to the pull-request comments endpoint. Treat 5xx as retryable.
4. Tests for both modes.

### M1-10 Smoke test
1. Save one sanitized payload fixture in scripts/fixtures.
2. scripts/smoke.sh computes the HMAC with openssl, POSTs to the gateway and polls the worker logs for the review line (30 second limit).
3. Run it twice in a row to confirm duplicate handling.

### M1-11 CI
1. Workflow with a gateway job (Go 1.23, go vet and go test) and a worker job (Python 3.12, pytest).
2. Run on push and pull_request. Cache dependencies.
3. Add the status badge to the README.

### M1-12 README and demo
1. Document clone, configure, run, test and demo steps.
2. Add the architecture diagram and a short section on design decisions: why Redis Streams, why acknowledge-then-process, why dry-run by default.
3. Record a short terminal demo (GIF or screenshots) of a webhook becoming a review.

## Definition of done for Milestone 1

- All acceptance criteria 1 to 9 in 02-spec.md pass.
- CI is green on main.
- README lets a fresh clone reach a passing smoke test.
- Update the README status line from "specified" to "Milestone 1 complete" and open the Milestone 2 spec.
