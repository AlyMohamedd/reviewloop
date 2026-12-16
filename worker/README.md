# worker

Python service that consumes review jobs from Redis Streams, fetches the pull-request diff, reviews it with Claude (or the stub reviewer) and posts or logs the result.

Built in tickets M1-06 to M1-09. See docs/02-spec.md and docs/04-plan-m1.md. The parts are the consumer loop (read, acknowledge, reclaim, dead-letter), the diff fetcher (`diff_fetcher.py`, capped at 200 KB by whole files), the reviewer (`reviewer.py`) and the comment poster (`comment_poster.py`). `handler.py` ties them together.

The worker connects to `REDIS_URL`, with `REDIS_PASSWORD` when the URL holds no password (empty for a Redis without one).

At startup the worker applies `migrations/*.sql` to Postgres (`migrate.py`), from a background thread that retries until the database answers, so jobs never wait for it. It connects with `POSTGRES_PASSWORD`, plus `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER` and `POSTGRES_DB` (default `postgres`, 5432, `reviewloop`, `reviewloop`); without a password no database is used. An applied migration must not be edited: add a new file.

**Records** (`records.py`). Once an attempt's outcome is decided (after the acknowledgement or the dead-letter, or after a failure) the worker stores the job and its review: one `jobs` row per delivery ID, with status `retrying`, `completed`, `skipped` or `dead`, and at most one review with its findings. A thread of its own writes them (3 s connect and statement timeouts, a write given up on after 10 s, up to 100 waiting), so a database that is down or hangs never delays or fails a job; **the record is then lost** with a warning, as it is in a crash just after the acknowledgement. A row that is `completed` or `skipped` changes only if the job completes again, and a posted review is replaced only by another posted one. The diff is not stored, and strings that look like secrets (tokens, keys, private key blocks, `password=...`) are replaced first: a safeguard, not a guarantee. A comment posted on an attempt that then failed (a lost reply) stays recorded as not posted.

`REVIEW_PROVIDER` picks the reviewer (`stub`, `claude` or `gemini`). Unset, it is the stub when `ANTHROPIC_API_KEY` is empty (the default) and Claude when it is set. `REVIEW_PROVIDER=gemini` with `GEMINI_API_KEY` (and optionally `GEMINI_MODEL`) sends the diff to Google's Gemini API instead, in `gemini_reviewer.py`; it shares the schema, prompt and parsing in `reviewer.py`. A bad setting (an unknown provider, or `claude` or `gemini` without its key or with a malformed key or model) makes `main.py` log an error and exit with status 1 before it connects to Redis; the message never contains a key. **The free Gemini tier may use prompts to improve Google's products, so use it only on public or throwaway repositories** (the root README has the details). A Gemini 429, 5xx or network error fails that call at once with `Retry-After` logged, and nothing sleeps or retries inside the job. Gemini reviews a larger diff file by file (small files together, at most 8 calls, 3 at a time); if some calls fail, the job is retried while attempts remain, and only the last attempt posts the others' findings and names the files not reviewed; if all fail the job fails. The consumer tells the handler the attempt (`Job.attempt`, `Job.last_attempt`).

Only `REVIEW_DRY_RUN=false` posts the review as a comment on the pull request, which needs a `GITHUB_TOKEN`. Any other value, or none, is a dry run: the comment is only logged, in the `body` field of the line `dry run: review comment not posted`. A live run without `ANTHROPIC_API_KEY` posts a comment marked as a stub review.

In a dry run with no `GITHUB_TOKEN` (the default) the worker does not call GitHub: it logs a warning and reviews the made-up diff in `sample_diff.py`. A sample review is never posted.

## Tests

From `worker/`, in Git Bash:

~~~
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # .venv/bin/python on Linux and macOS
.venv/Scripts/python -m pytest
~~~

The tests need a real Redis. With `TEST_REDIS_URL` set they use that server, which must be disposable because they delete `reviews:jobs` and `reviews:dead`. Otherwise they start a `redis:7-alpine` container with the docker CLI and remove it afterwards. The database tests are skipped unless `TEST_DATABASE_URL` points at a disposable Postgres (see the root README). The SIGTERM process test is skipped on Windows.
