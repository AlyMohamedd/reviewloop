# worker

Python service that consumes review jobs from Redis Streams, fetches the pull-request diff, reviews it with Claude, Gemini or the stub reviewer, posts or logs the result, and records it in Postgres. The same folder holds the read-only [API](#api) over those records.

Built in tickets M1-06 to M1-09, the records and API in M2-01 to M2-03. See docs/02-spec.md, docs/04-plan-m1.md and docs/06-plan-m2.md. The parts are the consumer loop (read, acknowledge, reclaim, dead-letter), the diff fetcher (`diff_fetcher.py`, capped at 200 KB by whole files), the reviewer (`reviewer.py`) and the comment poster (`comment_poster.py`). `handler.py` ties them together.

The worker connects to `REDIS_URL`, with `REDIS_PASSWORD` when the URL holds no password (empty for a Redis without one).

At startup the worker applies `migrations/*.sql` to Postgres (`migrate.py`), from a background thread that retries until the database answers, so jobs never wait for it. It connects with `POSTGRES_PASSWORD`, plus `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER` and `POSTGRES_DB` (default `postgres`, 5432, `reviewloop`, `reviewloop`); without a password no database is used. An applied migration must not be edited: add a new file.

**Records** (`records.py`). Once an attempt's outcome is decided (after the acknowledgement or the dead-letter, or after a failure) the worker stores the job and its review: one `jobs` row per delivery ID, with status `retrying`, `completed`, `skipped` or `dead`, and at most one review with its findings. A thread of its own writes them (3 s connect and statement timeouts, a write given up on after 10 s, up to 100 waiting), so a database that is down or hangs never delays or fails a job; **the record is then lost** with a warning, as it is in a crash just after the acknowledgement. A row that is `completed` or `skipped` changes only if the job completes again, and a posted review is replaced only by another posted one. The diff is not stored, and strings that look like secrets (tokens, keys, private key blocks, `password=...`) are replaced first: a safeguard, not a guarantee. A comment posted on an attempt that then failed (a lost reply) stays recorded as not posted. `posted` means the review was written to the pull request (a new comment or an update), not that it is still what the comment shows.

## API

`api.py` is a second service (`api` in Compose: this image, another command), a read-only API over the records on 127.0.0.1:8081. It applies the migrations at startup, like the worker.

~~~bash
curl -s -H "Authorization: Bearer $DASHBOARD_TOKEN" http://127.0.0.1:8081/api/reviews
~~~

`$DASHBOARD_TOKEN` is the value you set in `.env` (your shell does not read that file by itself). Empty, or a value starting `change-me` (the public placeholder of `.env.example`), turns the token off and logs a warning at startup. After changing it run `docker compose up -d`.

Every `/api` request needs **either** that bearer token **or** a valid session cookie (`rl_session`) from the GitHub login below, whose login is still in `DASHBOARD_ALLOWED_LOGINS`. With neither, the answer is 401.

### Login endpoints (`login.py`)

The dashboard's nginx forwards `/auth/` to the API; the registered callback is `http://127.0.0.1:3000/auth/callback`.

| Endpoint | What it does |
|---|---|
| `GET /auth/login` | A random state in an `rl_state` cookie (10 minutes, `HttpOnly`, `SameSite=Lax`, path `/auth`), then 302 to `https://github.com/login/oauth/authorize` with `client_id`, `redirect_uri` and `state` |
| `GET /auth/callback?code&state` | State missing or not equal to the cookie (constant time), or an `error` parameter: 400, nothing exchanged. Otherwise the code is exchanged (POST, with the client ID and secret), `GET https://api.github.com/user` gives the login, the user token is dropped. A login not on the list: 403 plain text. A GitHub failure or timeout (5 s each call, redirects not followed): 502, generic. Success: the state cookie is cleared, `rl_session` is set (`login.expiry.HMAC-SHA256`, 8 hours, `HttpOnly`, `SameSite=Lax`, path `/`, no `Secure`: the page is plain http) and the answer is 302 to `/` |
| `GET /auth/me` | `{"login": "name"}` for a session, `{"login": null}` for the bearer token, else 401 |
| `POST /auth/logout` | Clears the cookie. Needs the header `X-Requested-With: reviewloop`, which another site's form cannot send (403 without); GET is 405 |

Without `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET` and a `SESSION_SECRET` of at least 16 characters (not starting `change-me`), `/auth/login` and `/auth/callback` answer 503 and no session is accepted; the API still starts and the token still works. Nothing from GitHub's answers, no code, token, secret or cookie value is logged or returned.

GET only. `/healthz` (`{"status":"ok"}`) needs no token and does not check the database. Errors are `{"error": "..."}` with 400 (a bad parameter), 401 (no or wrong credentials), 404, 405, 500 or 503 (database unavailable or not yet migrated). No CORS headers are sent, so a page from another origin cannot read the answers: the dashboard forwards `/api` from its own origin. A statement times out after 3 s, a connection is cut after 15 s, and at most 16 are served at once (further ones are closed).

**`GET /api/reviews?limit=&before=`**: jobs, newest first (in the order they were first recorded), including those without a review. `limit` is 1 or more, default 20, capped at 100. `before` is an `id`: only older jobs. `next_before` is the `before` of the next page, or `null` at the end. Other or repeated parameters are refused.

~~~json
{
  "items": [{
    "id": 7,
    "delivery_id": "1b4f...",
    "repo": "octo-org/example",
    "pr_number": 42,
    "head_sha": "aaaa...",
    "action": "opened",
    "status": "completed",
    "attempts": 1,
    "enqueued_at": "2026-12-16T10:00:00Z",
    "started_at": "2026-12-16T10:00:00.120000Z",
    "finished_at": "2026-12-16T10:00:01.500000Z",
    "duration_ms": 1380,
    "error": null,
    "review": {
      "reviewer": "stub",
      "model": null,
      "posted": false,
      "sample": true,
      "truncated": false,
      "created_at": "2026-12-16T10:00:01.510000Z",
      "findings": {"total": 0, "info": 0, "warning": 0, "error": 0},
      "failed_files_count": 0,
      "dropped_files_count": 0
    }
  }],
  "next_before": null
}
~~~

- `status` is `retrying`, `completed`, `skipped` or `dead`. `review` is `null` for a job without one; a `retrying` or `dead` job may have a partial or unposted one.
- `repo`, `pr_number`, `head_sha`, `action`, the times, `duration_ms`, `error` and `model` can be `null`.
- `sample` (the built-in sample diff, not the pull request) and `truncated` (only part of the diff was reviewed) are `null`, unknown, for reviews stored before M2-03.

**`GET /api/reviews/{id}`**: one job, the same object. Its `review`, if not `null`, has `finding_counts` in place of the counts under `findings`, and adds:

~~~json
{
  "finding_counts": {"total": 1, "info": 0, "warning": 0, "error": 1},
  "summary": "...",
  "findings": [{"file": "a.py", "line": 3, "severity": "error", "comment": "..."}],
  "failed_files": ["c.py (HTTP 503)"],
  "dropped_files": ["big.bin"],
  "more_dropped_files": false
}
~~~

`dropped_files_count` can be larger than the names in `dropped_files`; `more_dropped_files` means there may be still more, not counted (`null` if unknown). Findings are in the reviewer's order, at most 1000. `summary`, `comment`, `file`, the file lists and `error` are untrusted text: show them as text, never as HTML or Markdown.

**`GET /api/stats`**: `average_duration_ms` is over completed jobs, `null` if there are none.

~~~json
{
  "jobs": {"total": 1, "by_status": {"retrying": 0, "completed": 1, "skipped": 0, "dead": 0}},
  "reviews": {"total": 1, "posted": 0, "sample": 1, "truncated": 0},
  "findings": {"total": 0, "info": 0, "warning": 0, "error": 0},
  "average_duration_ms": 1380
}
~~~

## Metrics

`metrics.py` serves Prometheus metrics for the worker and the queue on `METRICS_ADDR` (default `:9101`; `off` disables it), `/metrics` only. The `api` service, which runs the same image, starts no metrics server. Series and rules: docs/02-spec.md, "Worker and queue metrics". `tests/test_metrics.py` runs against a real Redis with a fake clock.

`tracing.py` (ticket M4-04) adds OpenTelemetry spans when `OTEL_EXPORTER_OTLP_ENDPOINT` is set and does nothing otherwise: `worker.job` continues the gateway's trace from the stream entry's `traceparent` field, `worker.external_call` wraps each GitHub or Gemini call, and the job's log lines gain `trace_id`. Spans hold fixed names only. `tests/test_tracing.py` uses an in-memory exporter; `tests/test_multi_worker.py` runs three workers on one group.

## Reviewers

`REVIEW_PROVIDER` picks the reviewer (`stub`, `claude` or `gemini`). Unset, it is the stub when `ANTHROPIC_API_KEY` is empty (the default) and Claude when it is set. `REVIEW_PROVIDER=gemini` with `GEMINI_API_KEY` (and optionally `GEMINI_MODEL`) sends the diff to Google's Gemini API instead, in `gemini_reviewer.py`; it shares the schema, prompt and parsing in `reviewer.py`. A bad setting (an unknown provider, or `claude` or `gemini` without its key or with a malformed key or model) makes `main.py` log an error and exit with status 1 before it connects to Redis; the message never contains a key. **The free Gemini tier may use prompts to improve Google's products, so use it only on public or throwaway repositories** (the root README has the details). A Gemini 429, 5xx or network error fails that call at once with `Retry-After` logged, and nothing sleeps or retries inside the job. Gemini reviews a larger diff file by file (small files together, at most 8 calls, 3 at a time); if some calls fail, the job is retried while attempts remain, and only the last attempt posts the others' findings and names the files not reviewed; if all fail the job fails. The consumer tells the handler the attempt (`Job.attempt`, `Job.last_attempt`).

Only `REVIEW_DRY_RUN=false` writes the review to the pull request, which needs a GitHub App (below) or a `GITHUB_TOKEN` (Pull requests: Read and write; updating needs no more than posting). Any other value, or none, is a dry run: the comment is only logged, in the `body` field of the line `dry run: review comment not posted`. A live run without `ANTHROPIC_API_KEY` posts a comment marked as a stub review.

A pull request has **one** review comment. `find_comment` looks for the newest comment by the token's own account whose first line is this pull request's hidden marker. None: `POST`. Same head commit: nothing is done, no model call. Another head: `PATCH /repos/{repo}/issues/comments/{id}` replaces the whole body (marker, header and review), and a 404 there leads to a `POST`; any other failure fails the job, and the retry looks again. Before replacing anything, the worker asks for the pull request's current head (`GET /repos/{repo}/pulls/{n}`): a job for an older commit is acknowledged without a review. The `PATCH` and a following `POST` share one 10 second budget.

In a dry run with neither a GitHub App nor a `GITHUB_TOKEN` (the default) the worker does not call GitHub: it logs a warning and reviews the made-up diff in `sample_diff.py`. A sample review is never posted.

## GitHub authentication (`github_auth.py`)

Two modes. **App mode**: `GITHUB_APP_ID` is set and the private key file is mounted (compose mounts `GITHUB_APP_PRIVATE_KEY_PATH` read-only at `/run/secrets/github-app.pem`, in this container only; an empty file there means no key). **Token mode**: only `GITHUB_TOKEN`. **When both are set the app wins.** The mode is decided once, at startup (`github_auth.setup()` in `main.py`), and a half-configured app (an ID without a readable, valid RSA key; a key without an ID; an ID that is not a positive number) makes the worker log one clear error and exit with status 1. It never falls back to `GITHUB_TOKEN`. Nothing logs the key, a JWT or a token; `logs.redact` also removes JWTs, PEM blocks and every installation token the process has seen.

In app mode a job goes like this:

1. The installation: `installation_id` of the job (copied by the gateway from the webhook's `installation.id`) if present, otherwise `GET /repos/{owner}/{repo}/installation` with the app's JWT (remembered per repository).
2. The token: `POST /app/installations/{id}/access_tokens` with a JWT (RS256, `iat` 60 seconds in the past, `exp` 8 minutes ahead, `iss` the app ID). The token is cached per installation, thread-safe, until 5 minutes before it expires (the clock is injectable in tests), so a warm worker makes no authentication request.
3. Every GitHub call of the job (the comment lookup, the diff, the `PATCH` or `POST`) uses that one token. A 401 in the lookup or the diff drops the token, fetches a new one and repeats the call once. A 401 when writing the comment drops the cached token and fails the job, so that the retry starts with a new one: writing makes no authentication request, which keeps the 60 second reclaim time (all authentication runs before the review, inside the job's 40 seconds; its requests share an 8 second budget, with 2 and 3 second timeouts each).
4. The duplicate check: `GET /app` (with the JWT, once per process) gives the app's slug, and a comment counts as the app's own only if its first line is this pull request's marker **and** its author's login is `<slug>[bot]`. `GET /user`, which an app token cannot call, is used only in token mode.

In a dry run an app counts as credentials: the real diff is fetched, as with a `GITHUB_TOKEN`, and no comment is written.

## Tests

From `worker/`, in Git Bash:

~~~
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # .venv/bin/python on Linux and macOS
.venv/Scripts/python -m pytest
~~~

The tests need a real Redis. With `TEST_REDIS_URL` set they use that server, which must be disposable because they delete `reviews:jobs` and `reviews:dead`. Otherwise they start a `redis:8-alpine` container with the docker CLI and remove it afterwards. The database tests are skipped unless `TEST_DATABASE_URL` points at a disposable Postgres (see the root README). The SIGTERM process test is skipped on Windows.
