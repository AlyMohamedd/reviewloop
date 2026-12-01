# worker

Python service that consumes review jobs from Redis Streams, fetches the pull-request diff, reviews it with Claude (or the stub reviewer) and posts or logs the result.

Built in tickets M1-06 to M1-09. See docs/02-spec.md and docs/04-plan-m1.md. So far: the consumer loop (read, acknowledge, reclaim, dead-letter), the diff fetcher (`diff_fetcher.py`, capped at 200 KB by whole files) and the reviewer (`reviewer.py`). `handler.py` ties them together; nothing is posted or logged as a comment yet.

With `ANTHROPIC_API_KEY` empty (the default) a stub reviewer returns a fixed result. With a key, the diff is sent to Claude.

With `REVIEW_DRY_RUN` true (the default) and no `GITHUB_TOKEN`, the worker does not call GitHub: it logs a warning and uses the made-up diff in `sample_diff.py`. Set a token, or set `REVIEW_DRY_RUN=false`, to fetch the real pull-request diff.

## Tests

From `worker/`, in Git Bash:

~~~
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # .venv/bin/python on Linux and macOS
.venv/Scripts/python -m pytest
~~~

The tests need a real Redis. With `TEST_REDIS_URL` set they use that server, which must be disposable because they delete `reviews:jobs` and `reviews:dead`. Otherwise they start a `redis:7-alpine` container with the docker CLI and remove it afterwards. The SIGTERM process test is skipped on Windows.
