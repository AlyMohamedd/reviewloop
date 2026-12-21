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

# Hardening tickets (after Milestone 1)

Work done before trying ReviewLoop on a real repository, in this order. None of these tickets changes what a review says, and `REVIEW_DRY_RUN` stays `true` by default. Every ticket is also done only when the gateway and worker tests and `scripts/smoke.sh` pass, the pull request is merged, docs/PROGRESS.md has an entry and the README's known limitations match the result.

| ID | Ticket | Depends on |
|---|---|---|
| H-01 | Network exposure: loopback-only ports and a Redis password | M1-12 |
| H-02 | Durability: Redis append-only persistence on a named volume | H-01 |
| H-03 | Flaky worker process test | M1-12 |
| H-04 | Gateway: bound the memory used by in-flight request bodies | M1-12 |
| H-05 | Worker: no duplicate review comments | M1-12 |

## H-01 Network exposure
Publish the gateway and Redis ports only on the loopback address, and require a Redis password set through `REDIS_PASSWORD`.

Acceptance criteria:
1. docker-compose.yml publishes ports 8080 and 6379 on 127.0.0.1 only.
2. `.env.example` and the configuration table in docs/02-spec.md list `REDIS_PASSWORD`. Compose Redis refuses commands without the password.
3. The gateway and worker connect with the password. It never appears in logs, error text or script output.
4. The Redis health check, `scripts/smoke.sh` and the other scripts work with the password.
5. What happens when `REDIS_PASSWORD` is empty or missing, which characters it may contain, and what someone with an older `.env` must do are defined and documented.

- Done when: on a fresh clone, the documented quick start passes the smoke test, an unauthenticated Redis command is refused, and the published ports are bound to 127.0.0.1.

## H-02 Durability
Turn on Redis append-only persistence and keep the data in a named volume.

Acceptance criteria:
1. Compose Redis runs with append-only persistence on a named volume.
2. A job queued while the worker is stopped survives `docker compose down` followed by `up`, and is then processed.
3. Dedupe keys and the dead-letter stream survive the same cycle.
4. An automated test or smoke step proves criterion 2.
5. The README says what is kept, what can still be lost and how to wipe the data on purpose.

- Done when: the automated check for criterion 2 passes on a fresh clone.

## H-03 Flaky test
Fix `test_main_logs_json_and_processes_a_job`, which can fail because starting the worker may take close to its fixed 15 second wait.

Acceptance criteria:
1. The cause is confirmed with measurements.
2. The test waits for the worker to be ready, or uses a clearly more generous timeout; a worker that exits or never becomes ready still fails the test and shows its output. Other process tests with the same weakness are fixed too.
3. The full worker test suite passes 3 times in a row.
4. The worker's runtime behaviour does not change.

- Done when: three consecutive full runs pass, with their results recorded in docs/PROGRESS.md.

## H-04 Gateway limits
Cap concurrent request-body reads, or total in-flight body memory, so that many large unsigned uploads cannot exhaust memory.

Acceptance criteria:
1. The memory held by request bodies has a fixed upper bound, however many requests arrive at once.
2. The 25 MiB limit per body is unchanged.
3. A request that cannot be admitted gets a documented error status, and nothing is enqueued and no dedupe key is written.
4. Capacity is released after every request, including failed, cancelled and too slow ones.
5. `/healthz` and `/readyz` still answer while the limit is reached.
6. Automated tests cover the bound, rejection and release.

- Done when: the tests pass, and many concurrent large unsigned uploads against the compose gateway leave it running within the bound, after which a signed webhook is accepted.

## H-05 Duplicate comments
Before posting, check whether the bot (the account that owns `GITHUB_TOKEN`) already commented on this pull request for this head commit, for example with a hidden marker in the comment body. Skip or update instead of posting again.

Acceptance criteria:
1. Every posted comment carries a hidden marker identifying the pull request's head commit.
2. In live mode the worker looks through all existing comments (all pages) before posting, and skips or updates when its own comment for that commit exists.
3. A marker in someone else's comment, or inside review text, does not suppress the review.
4. A test covers the lost reply: the POST is accepted, the reply never arrives, and the retry leaves exactly one comment.
5. If the lookup fails, nothing is posted and the job is retried.
6. Dry run still sends no request to the comments endpoint.
7. The cases that can still produce a duplicate are documented.

- Done when: these tests pass against a mocked GitHub API.

# Provider tickets

Work on which model reviews the diff. `REVIEW_DRY_RUN` stays `true` by default. G-01 did not change the comment format; G-02 does.

| ID | Ticket | Depends on |
|---|---|---|
| G-01 | Worker: Gemini reviewer | H-05 |
| G-02 | Worker: review quality and an honest comment | G-01 |
| G-03 | Worker: retry a partial review before posting it | G-02 |

### G-01 Gemini reviewer
Add a Gemini reviewer next to the stub and Claude reviewers so ReviewLoop can run on a free Google Gemini API key.
Acceptance criteria:
1. REVIEW_PROVIDER selects the reviewer: stub, claude or gemini. Unset keeps today's behaviour (Claude if ANTHROPIC_API_KEY is set, otherwise the stub). An unknown value, or an explicit provider whose key is missing, stops the worker at startup with a clear message that never shows a key.
2. GeminiReviewer has the same interface as the others and the same output schema validation, one repair retry, and the 45 second job deadline (including the diff fetch); `truncated` comes from the fetcher.
3. The endpoint and the default Flash model ID come from the current Google documentation at ai.google.dev (page and date recorded in PROGRESS.md); GEMINI_MODEL overrides it; GEMINI_API_KEY comes from the environment, is sent in a header, and is never logged or put in an error.
4. HTTP 429 (and 5xx and network errors) fail the job with the Retry-After value logged. The worker never sleeps or loops inside the job, so a rate limit cannot cause a tight loop; the queue's existing retry delay applies. A test shows one request per attempt.
5. Blocked, empty, safety-filtered and cut-off (max tokens) responses are handled and fail or repair as appropriate.
6. Tests mock the API; none needs a key or the network.
7. .env.example and the README document REVIEW_PROVIDER, GEMINI_API_KEY and GEMINI_MODEL, and warn clearly that the free Gemini tier may use prompts to improve Google products, so it should only be used on public or throwaway repositories (and that dry run still sends the diff to Google when a key is set). Scripts that refuse to run with an Anthropic key (smoke.sh, durability and other scripts) also refuse with a Gemini key or REVIEW_PROVIDER=gemini.
8. REVIEW_DRY_RUN stays "true" by default; the Claude and stub behaviour, the prompt's treatment of the diff as untrusted data and the comment format do not change.

- Done when: the worker tests pass with the Gemini API mocked, and `scripts/smoke.sh` passes on a fresh clone with the stub.

### G-02 Review quality and an honest comment
Fix what the first dry-run trial found: the comment named the wrong reviewer, a truncated review did not say which files were skipped, and logic bugs were missed on a larger change.
Acceptance criteria:
1. The posted comment names the real reviewer and model ("Review by Gemini (gemini-3.5-flash-lite)", "Review by Claude (<model>)", "Review by stub"). Nothing is hard-coded to Claude.
2. When the diff is truncated by the 200 KB cap, the comment lists the names of the files that were not reviewed.
3. The default Gemini model is gemini-3.5-flash-lite; GEMINI_MODEL still overrides it. .env.example and the README say so.
4. The Gemini reviewer reviews per file, or small groups of files under a size limit, in separate calls, at most 3 in flight, and merges the findings into the one comment. The review prompt has an explicit checklist (injection; unsafe deserialization or eval; authentication and authorization; secrets or passwords in logs; path traversal; arithmetic and off-by-one logic errors; inverted conditions; missing error handling; resource leaks) and asks for every issue found, not only the top few.
5. One comment per pull request; REVIEW_DRY_RUN defaults to true; the job deadline stays below the 60 s reclaim idle time; a failed call for one file does not lose the findings of the others, and the comment names the files that failed.
6. Tests cover each of the above, including the deadline, partial failure and the list of skipped files. pytest, the Go tests, lint and CI pass.

- Done when: the worker and gateway tests pass with the APIs faked, CI is green, and `scripts/smoke.sh` passes on a fresh clone with the stub.

### G-03 Retry a partial review
Since G-02 a passing 429 or 503 on one call gives a partial comment that is never retried. Retry the job first and post a partial review only when no attempts remain.
Acceptance criteria:
1. When some Gemini calls of a job fail and others succeed, the job is retried while attempts remain; the partial review (naming the failed files) is posted (or logged in dry run) only on the final attempt. A later attempt where all calls succeed posts the full review.
2. A job where every call fails behaves as before (retried, then dead-lettered).
3. The job deadline plus the worst-case bounded steps stays below the 60 s reclaim time, with a test.
4. Tests use fakes only (no real Gemini or GitHub), including: partial on attempts 1 and 2 raises and posts nothing, partial on attempt 3 posts and acknowledges, recovery on attempt 2, all-fail unchanged, and an end-to-end path through the consumer with Redis showing that the attempt number reaches the handler.
5. `gateway/limits_test.go` is formatted with gofmt (formatting only), and the Go tests still pass.

- Done when: the worker and gateway tests pass with the APIs faked, CI is green, and `scripts/smoke.sh` passes on a fresh clone with the stub.

## G-04 Each service gets only its variables
`env_file` hands the whole of `.env` to the gateway and worker, so the internet-facing gateway holds tokens, keys and the database password.

Acceptance criteria:
1. The gateway gets only `WEBHOOK_SECRET`, `REDIS_URL` and `REDIS_PASSWORD`: never `GITHUB_TOKEN`, a model key, `POSTGRES_PASSWORD` or `DASHBOARD_TOKEN`.
2. No service uses `env_file`; every service lists its variables under `environment`, with the same defaults and behaviour as before, and no variable the code needs is lost.
3. An automated check, run in CI, parses the compose file and fails if a service gets a variable it does not need (or loses one), or if `env_file` returns. Tests show that it fails on bad compose files.
4. `.env.example` and the README say which service gets which variable, and that the shell now wins over `.env`.
5. `scripts/smoke.sh` and `scripts/test-scaffold.sh` work with the new file. `REVIEW_DRY_RUN` stays `true` by default.

- Done when: the worker and gateway tests pass, CI is green, and both scripts pass on a fresh clone with the stub.

## G-05 One comment per pull request
Each push added another comment. A pull request now has one, updated in place.

Acceptance criteria:
1. The first review is posted; a new head commit updates that comment with PATCH (marker head, header with the real reviewer and model, and review all replaced) instead of posting another.
2. The comment is found by the hidden marker on its first line, only among comments by the token's own account. Someone else's comment is never edited, and a marker imitated in model output is not picked up.
3. Of several own comments from the earlier behaviour, the newest (highest ID) is updated.
4. No marker found, or the comment deleted (also between the lookup and the update, a 404 on PATCH): a new comment is posted.
5. The same head commit (duplicate delivery) does nothing and calls no model.
6. A job for a head commit the pull request has moved past does not overwrite the comment.
7. A failed lookup, or an update that fails other than with 404, fails the job; a lost reply leads to no second comment. Dry run stays the default and writes nothing to GitHub.
8. Every bounded step of a job, including the PATCH and the POST after a 404, ends before the 60 s reclaim time, with a test. Dead-letter and the records' posted flag keep their meaning.
9. README, worker README and spec say so, including that updating needs the same token permission as posting.

- Done when: the worker and gateway tests pass with GitHub faked, CI is green, and `scripts/smoke.sh` passes on a fresh clone with the stub.

## G-06 Durability test with Postgres
`scripts/test-durability.sh` had not been run since Postgres was added, and did not check the records.

Acceptance criteria:
1. The script shows that the records (jobs, reviews, findings) are unchanged after `docker compose down` then `up`, and after Postgres is killed; a job is still processed while Postgres is down, and the running worker records again afterwards. The Redis checks remain.
2. It runs only in a compose project named `rl-g06-<timestamp>...` that did not exist before, passes that name to every compose command, and cleans up only with `docker compose -p <name> down -v`. No `docker volume rm`, no prune, no `docker compose config`.
3. It refuses to run if the project already has containers, volumes, networks or images, if a port it needs is in use, or if the compose file could name something outside the project.
4. It passes from a fresh clone with the stub reviewer, and what it finds is fixed.

- Done when: the script passes on a fresh clone, the worker and gateway tests pass and CI is green.

## D-01 README demo from the trial runs

Acceptance criteria:
1. The Demo section has a table of the three trial pull requests (time, findings, found and missed) and one real posted comment, from the test repository only.
2. The text says where the reviewer is weak, with the measured numbers.
3. No secret, token or tunnel address.
4. Statements in the README that the live path was never run are corrected.

# Milestone 2 tickets (plan: docs/06-plan-m2.md)

## M2-01 Postgres in Compose and migrations
Acceptance criteria:
1. A `postgres` service on 127.0.0.1:5432 only, with a named volume and a health check; Compose refuses to run without `POSTGRES_PASSWORD`, which has a placeholder in `.env.example`.
2. SQL migrations create tables for jobs, reviews and findings; they apply once each and are safe to run from two processes at once.
3. Tests run against a real disposable Postgres (also in CI).
Done when: a fresh clone comes up healthy, the tables exist, and the smoke test passes.

## M2-02 The worker records jobs and reviews
Acceptance criteria:
1. Every job attempt outcome is recorded: repo, PR, commit, action, status (retrying, completed, skipped, dead), attempts, times, duration, error.
2. Every review is recorded: reviewer, model, summary, findings, failed and dropped files, posted or dry run.
3. No diff and no secret is stored; token-like strings are redacted.
4. Writes happen after the job's outcome is decided; a database that is down or slow never fails, repeats or delays the acknowledgement of a job.
Done when: a smoke run leaves one completed job with its review in the database.

## M2-03 Read-only API
Acceptance criteria:
1. List (newest first, paged), one review with findings, and stats.
2. Every `/api` request needs the bearer token from `DASHBOARD_TOKEN` (placeholder in `.env.example`); no token configured means everything is refused; other methods than GET are refused.
3. Queries are parameterised; errors reveal no internals; the port is 127.0.0.1 only.
Done when: in the running stack the API returns the smoke test's review with the token and 401 without it.

## M2-04 Dashboard
Acceptance criteria:
1. Token entry; list of reviews with status; detail with findings and failed or dropped files; simple stats.
2. Review text is rendered as text only; a wrong token returns to the token entry.
3. Served by Compose on 127.0.0.1:3000 as a non-root user; component tests run in CI.
Done when: the dashboard loads from Compose and shows the smoke test's review.

## M2-05 Documentation
Acceptance criteria: README (run, variables, upgrade note, limitations, roadmap), worker README and spec describe what was built.

## M2-GA GitHub App and login (done by the two tickets below)
The owner registered the app (docs/07-github-app-todo.md). Split in two tickets.

### M2-GA-1: GitHub App authentication in the worker
Acceptance criteria:
- The worker signs an RS256 JWT (iat a minute in the past, exp within 9 minutes, iss `GITHUB_APP_ID`) with the key mounted read-only at a fixed path in the worker container only, exchanges it for an installation token, caches it until shortly before it expires (thread-safe, injectable clock) and uses it for the diff, the comment lookup, the post and the update, refreshing once on a 401.
- The installation ID comes from the job (`installation_id`, copied by the gateway from `installation.id`, optional, a positive integer, absent for repository webhooks) or, when absent, from `GET /repos/{owner}/{repo}/installation`.
- `GITHUB_TOKEN` mode keeps working when the app variables are unset; with both set the app wins; a half-configured app (an ID without a readable key, a key without an ID) stops the worker at startup with a clear message, never a silent fallback. No key, JWT or token in logs, errors or records.
- The duplicate check recognises the app's own comment by the marker and the author `<slug>[bot]` (slug from `GET /app`, cached), not by `GET /user`; G-05's update in place, the PATCH/404 fallback and the 60 second reclaim invariant are unchanged (all authentication steps counted, a warm worker adds none).
- Compose: the key mounted read-only into the worker only, working with `GITHUB_APP_PRIVATE_KEY_PATH` unset (committed empty placeholder) and with a Windows path; `GITHUB_APP_ID` to the worker only; the compose secret-leak check enforces this, and already refuses the login variables (client ID, client secret, `SESSION_SECRET`, `DASHBOARD_ALLOWED_LOGINS`) on every service but the api.
- Tests with fakes (throwaway RSA key): JWT shape and expiry, both installation lookups, caching, refresh, 401, duplicate check with an app token (another bot's or a user's comment ignored), startup failure, fallback, app wins, redaction. Docs: README, worker README, spec, docs/07.
- Done when: tests are green, and in a fresh clone `scripts/smoke.sh` passes with the placeholder setup (no key).

### M2-GA-2: dashboard login with GitHub
Acceptance criteria:
- The API reads `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, `SESSION_SECRET` and `DASHBOARD_ALLOWED_LOGINS` (only the api service gets them; `composecheck.Allowed["api"]` lists them and every other service is refused them), runs the OAuth web flow (callback `http://127.0.0.1:3000/auth/callback`, state in a 10 minute HttpOnly cookie checked in constant time, nothing exchanged on a mismatch; the user token dropped at once, every outbound call with a short timeout, every error generic) and signs in only the allowed logins (case-insensitive, empty means nobody; others get 403), with a signed, HttpOnly, SameSite=Lax session cookie of 8 hours (no Secure flag: plain http on 127.0.0.1).
- A missing, empty, short or `change-me` `SESSION_SECRET`, or a missing client ID or secret, turns the login off: the endpoints answer 503 and the API still starts.
- `/api/*` accepts the bearer `DASHBOARD_TOKEN` (kept for scripts and tests) or a valid session whose login is still on the list, checked on every request. GET only, no CORS. `GET /auth/me`, `POST /auth/logout` (custom header against cross-site requests; GET refused). nginx proxies `/auth/` with the CSP and headers unchanged.
- The dashboard has a "Sign in with GitHub" button next to the token entry, shows who is signed in, signs out in both modes and returns to the sign-in screen on a 401. In session mode no token is readable by the page.
- Tests with a fake GitHub on loopback (state, allowlist, tampering, expiry, wrong secret, revocation, disabled login, timeouts, cookie attributes, logout, no secrets in logs or answers), composecheck and dashboard component tests; README, worker README, docs/07 and the spec updated.
Done when: tests are green, and in a fresh clone `/auth/login` redirects to github.com with a state cookie, `/api` is 401 without credentials and works with the token, and the dashboard shows the sign-in button.

## Milestone 3: Kubernetes, Terraform, CI/CD (plan: docs/08-plan-m3.md)

## M3-01 Helm chart
Acceptance criteria:
1. `deploy/helm/reviewloop` renders Deployments for gateway, worker, api and dashboard, StatefulSets for redis and postgres, Services (ClusterIP only), and an Ingress for the gateway path `/webhooks/github` and health only.
2. Each container gets exactly the variables of its Compose service (G-04), secrets by `secretKeyRef` from an existing Secret; no `envFrom`, no value in the chart; the app key is a read-only file volume in the worker only.
3. `REVIEW_DRY_RUN` defaults to "true"; every container has requests, limits, readiness and liveness probes, runs non-root with no privilege escalation.
Done when: `helm lint` and `helm template` pass and a test compares the per-service variables with `composecheck`.

## M3-02 Dashboard works behind any DNS
Acceptance criteria: the dashboard's nginx resolver and API upstream come from environment variables with the Compose values as defaults; Compose behaves as before (smoke test passes), the chart sets the cluster DNS.
Done when: the dashboard image serves `/api` through Compose and the rendered config in the chart's values is used by the pod.

## M3-03 Network policies
Acceptance criteria: default-deny plus the allow rules in the plan; only the gateway is reachable from the ingress controller; Redis only from gateway and worker; Postgres only from worker and api; a test checks every rule.
Done when: the rendered policies pass the test; on a local cluster with a policy-enforcing network, a denied connection fails (see M3-08, or reported as not verifiable).

## M3-04 Chart checks
Acceptance criteria: `scripts/check-chart.sh` runs helm lint, template with default and production-like values, kubeconform (strict), the per-service variable test, the invariants (dry run default, no NodePort or LoadBalancer, no hostPort, limits on all containers) and a scan that no secret value is in any tracked file.
Done when: it passes from a fresh clone and fails on a planted bad value.

## M3-05 Terraform
Acceptance criteria: `deploy/terraform` with variables (no defaults for secrets, all `sensitive`), outputs, no provider credentials in code; README with what it creates and an estimated cost; `terraform fmt -check` and `validate` pass; a plan against a local cluster or with mocked providers.
Done when: validate passes in a container and the plan lists only the expected objects.

## M3-06 CI additions
Acceptance criteria: CI runs the chart checks, Terraform fmt and validate, and a Trivy scan of the images; third-party actions pinned by major version like the existing ones; permissions read-only.
Done when: the workflow file parses and every command in it was run locally.

## M3-07 Release workflow and dependency updates
Acceptance criteria: on tags `v*` only: build, scan, push to a registry placeholder with `GITHUB_TOKEN`; nothing runs on branches or pull requests; no repository secret needed to merge. `dependabot.yml` for gomod, pip, npm, docker, github-actions.
Done when: the files are valid and a dry local build of all three images succeeds.

## M3-08 Local cluster smoke test
Acceptance criteria: on a kind cluster, the chart with the stub reviewer and dry run on passes a smoke test (signed webhook in, job processed, record in the API); the cluster and its images are deleted afterwards.
Done when: `scripts/test-k8s.sh` passes, or the report says exactly why it could not run.

## M3-09 Deploy docs and roadmap
Acceptance criteria: `docs/09-deploy.md` lists every manual step (cloud account, cluster, domain and TLS, secrets, GitHub App webhook URL, first install) with cost, and what was not verified; README and roadmap updated.

## Milestone 4: observability, autoscaling, load testing (plan: docs/10-plan-m4.md)

Status: built on branch m4-plan (see docs/PROGRESS.md for each ticket, with what was and was not verified; the KEDA run on kind and a run on GitHub were not done). Order as built: M4-01, 02, 03, 05, 06, 08, 09, 04, 07, 10. Every ticket keeps the invariants in the plan (dry run default, one comment per pull request, G-04 per-service variables, loopback only, no secret or repository content in metrics, spans or logs, and observability never makes a request fail).

## M4-01 Redis versions match
Acceptance criteria:
1. One Redis major version everywhere: the Helm chart default (`images.redis` in `values.yaml`), the CI service container, the testcontainers images in the Go tests, the Python test fixtures, the README and worker README examples all use the same tag as `docker-compose.yml` (currently `redis:8-alpine`).
2. The golden render `gateway/internal/chartcheck/testdata/rendered-default.yaml` is regenerated with `scripts/check-chart.sh --update`; nothing else in it changes.
3. A test fails when the Compose, chart and CI tags differ, so they cannot drift again.
Done when: the Go tests, pytest (including the Redis auth tests against the new image), the Compose smoke test twice, `check-chart.sh` and the Trivy scan pass; on kind the chart's Redis starts and the smoke test passes, or the report says why not. (Redis 8 is also offered under the AGPL; note the licence choice of the `redis` image in the docs.)

## M4-02 Gateway metrics
Acceptance criteria:
1. The gateway serves Prometheus metrics on its own port (`METRICS_ADDR`, default `:9100`), not on the webhook port; Compose does not publish it to the host.
2. Counters for webhooks by outcome (accepted, duplicate, ignored, bad_signature, too_large, busy, invalid), histograms for request and enqueue duration; labels come from fixed sets only.
3. A failure to serve or update metrics never changes a response; `/healthz`, `/readyz` and the memory limiter behave as before.
Done when: table-driven tests cover every outcome and a scrape shows the numbers, the existing gateway tests and composecheck pass, and the smoke test passes.

## M4-03 Worker and queue metrics
Acceptance criteria:
1. The worker serves `/metrics` on `METRICS_PORT` (default 9101): jobs by result (done, retried, failed, dead_lettered), review duration, GitHub and Gemini call duration and error counts, reclaim count.
2. Queue depth from Redis at scrape time: stream length, pending entries and age of the oldest pending entry (cached for a few seconds); a Redis error is reported as a scrape-level error metric, not an exception in the job loop.
3. No repository, pull request, user, delivery id, token or diff in any label or in any metric output; a test scrapes after a job with a secret-looking diff and searches the output.
Done when: tests pass with a fake Redis and a fake clock, the worker tests still pass (1100+), and the smoke test passes.

## M4-04 Tracing with OpenTelemetry
Acceptance criteria:
1. Off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set; unset means a no-op tracer and no new network connection.
2. One trace per delivery: gateway span, Redis hand-off (W3C `traceparent` stored in a field of the stream entry and read by the worker; entries without it still work), worker spans for fetch, review and post, with no `delivery_id`, repository or any request data as an attribute (owner's rule for the M4 run; the trace id is added to the log lines instead, so a log line leads to its trace) and the trace id added to the JSON log lines.
3. No secret, diff or comment text in any attribute; an exporter that is down or slow never delays or fails a job or a request (bounded queue, short timeout, drop on overflow).
Done when: tests with an in-memory exporter check the parent-child links across the Redis hand-off, the no-op mode, the exporter-down case and the absence of secrets; the smoke test passes with tracing off.

## M4-05 Local observability stack
Acceptance criteria:
1. A Compose profile `observability` with Prometheus, Grafana, an OpenTelemetry Collector and Tempo, images pinned by tag, every published port on 127.0.0.1, not started by a plain `docker compose up`.
2. Provisioned from files: Prometheus scrape config and alert rules (queue age over 5 minutes, dead-lettered jobs, gateway 5xx rate, a target down), Grafana data sources and one dashboard (request rate and errors, latency, queue depth and age, worker count). Grafana's admin password comes from `.env` (listed in `.env.example`, "change-me" refused, no default in a committed file).
3. `docker compose --profile observability up` starts it; after a smoke run the dashboard shows the webhooks and a trace for the delivery is found in Tempo.
Done when: `promtool check config` and `check rules` pass, a test checks that every dashboard query uses an existing metric, `composecheck` covers the profile (loopback only, pinned tags, no secret value), and the stack was started and checked locally, or the report says why not.

## M4-06 Chart integration
Acceptance criteria:
1. Metrics ports on the gateway and worker Services (ClusterIP); an optional `ServiceMonitor` per service (`metrics.serviceMonitor.enabled`, default false); OTLP environment variables only when set; the G-04 per-service variable lists updated in the chart and in `composecheck`.
2. The NetworkPolicy lets only `metrics.scrapeNamespace` reach the metrics ports; the Ingress still exposes only the webhook path and health.
3. `check-chart.sh` and `check-terraform.sh` pass with the new values; Terraform passes through the new values without a secret in them.
Done when: the golden render is regenerated and reviewed, kubeconform (strict) passes, every rule has a chartcheck test, and on kind the metrics port answers from inside the cluster.

## M4-07 Autoscaling on queue depth
Acceptance criteria:
1. An optional KEDA `ScaledObject` for the worker (`autoscaling.enabled`, default false, `minReplicas` 1, `maxReplicas` from values) using the Redis Streams trigger, authenticated from the existing Secret by reference; `terminationGracePeriodSeconds` above the longest job; no scale to zero.
2. Correctness with several workers: N workers on one consumer group process every job exactly once, post one comment per pull request, and leave nothing pending, tested locally with `docker compose up --scale worker=3` and in a unit/integration test with a fake poster.
3. Scale-down on SIGTERM finishes the current job (existing behaviour kept and tested).
Done when: the rendered ScaledObject passes kubeconform with the KEDA schema (or the report says it was skipped and why), the multi-worker test passes, and on kind KEDA scales the worker up under a queue of stub jobs and back down, or the report says exactly why that could not run.

## M4-08 Load test
Acceptance criteria:
1. `scripts/loadtest/` with a k6 script (signed webhooks, HMAC from a test secret, stub reviewer, dry run) and a runner script using a pinned `grafana/k6` image; scenarios ramp, spike and a short soak; it refuses any host but `127.0.0.1`.
2. Thresholds: p95 gateway latency, zero lost jobs, zero duplicate comments, queue drained at the end; the run exits non-zero when one fails.
3. Results saved under `logs/` (ignored by git); the numbers used in the write-up are copied into `docs/11-writeup.md` with the machine and the settings.
Done when: `k6 inspect` passes in CI, the runner passes locally with the observability stack on, and the report states the measured numbers and what they do not show.

## M4-09 CI additions
Acceptance criteria: CI runs `promtool` on the config and rules, the dashboard query test, the new Go and Python tests, `composecheck` for the new profile, and Trivy on the new third-party images (HIGH or CRITICAL with a fix fails); action versions pinned like the existing ones, permissions read-only; Dependabot covers the new dependencies and images; the load test itself is not in CI.
Done when: the workflow file parses (`scripts/check-workflows.sh`) and every command in it was run locally.

## M4-10 Write-up and roadmap
Acceptance criteria: `docs/11-writeup.md` as described in the plan (problem, architecture, decisions and rejected options, how each invariant is tested, load-test results with the machine, what is not verified); README gets an "Observability" section and the roadmap row; `docs/09-deploy.md` gets the owner's steps for monitoring and KEDA.
Done when: every number in the write-up is traceable to a log or a command in the document, and README links resolve.
