# worker

Python service that consumes review jobs from Redis Streams, fetches the pull-request diff, reviews it with Claude (or the stub reviewer) and posts or logs the result.

Built in tickets M1-06 to M1-09. See docs/02-spec.md and docs/04-plan-m1.md. The parts are the consumer loop (read, acknowledge, reclaim, dead-letter), the diff fetcher (`diff_fetcher.py`, capped at 200 KB by whole files), the reviewer (`reviewer.py`) and the comment poster (`comment_poster.py`). `handler.py` ties them together.

The worker connects to `REDIS_URL`, with `REDIS_PASSWORD` when the URL holds no password (empty for a Redis without one).

With `ANTHROPIC_API_KEY` empty (the default) a stub reviewer returns a fixed result. With a key, the diff is sent to Claude.

Only `REVIEW_DRY_RUN=false` posts the review as a comment on the pull request, which needs a `GITHUB_TOKEN`. Any other value, or none, is a dry run: the comment is only logged, in the `body` field of the line `dry run: review comment not posted`. A live run without `ANTHROPIC_API_KEY` posts a comment marked as a stub review.

In a dry run with no `GITHUB_TOKEN` (the default) the worker does not call GitHub: it logs a warning and reviews the made-up diff in `sample_diff.py`. A sample review is never posted.

## Tests

From `worker/`, in Git Bash:

~~~
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # .venv/bin/python on Linux and macOS
.venv/Scripts/python -m pytest
~~~

The tests need a real Redis. With `TEST_REDIS_URL` set they use that server, which must be disposable because they delete `reviews:jobs` and `reviews:dead`. Otherwise they start a `redis:7-alpine` container with the docker CLI and remove it afterwards. The SIGTERM process test is skipped on Windows.
