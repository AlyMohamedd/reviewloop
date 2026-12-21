# ReviewLoop

[![CI](https://github.com/AlyMohamedd/reviewloop/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/AlyMohamedd/reviewloop/actions/workflows/ci.yml)

An AI pull-request review service. It receives GitHub pull-request webhooks, queues the work, has Claude review each diff, and posts the review back to the pull request. It records each job and review in PostgreSQL and shows them on a local [dashboard](#dashboard).

**Status:** Milestone 1 complete. Milestone 2 (records, read-only API, dashboard, GitHub App authentication and dashboard login with GitHub) is built; registering the GitHub App is [the owner's step](docs/07-github-app-todo.md). Login with GitHub has only been tested against a fake GitHub, never against the real one. The review path has been run with real GitHub webhooks, the GitHub API and Gemini on a test repository ([results](#demo)). The Claude reviewer is **only tested against mocks and has never been run against the real API**. The dashboard has only been tried in Chrome with the stub review.

Contents: [Quick start](#quick-start) · [Upgrading](#upgrading-from-milestone-1) · [Dashboard](#dashboard) · [Redis password](#redis-password) · [Data and durability](#data-and-durability) · [Demo](#demo) · [Tests](#tests) · [Architecture](#architecture) · [Design decisions](#design-decisions) · [Providers](#reviewer-providers) · [Real GitHub](#connecting-a-real-github-repository) · [Dead letters](#dead-letters) · [Known limitations](#known-limitations)

## Quick start

No GitHub account, API key or cloud service is needed.

### Prerequisites

| Needed for | Tools |
|---|---|
| Running the stack | Git, and Docker with Compose 2.24 or newer, running (Docker Desktop on Windows) |
| Smoke test and demo | bash and curl; openssl or Python 3 (the demo needs openssl) |
| Gateway tests | Go 1.26 or newer (see `gateway/go.mod`) and Docker |
| Worker tests | Python 3.12 and Docker |
| Dashboard tests | Node.js 18, 20, or 22 or newer, and npm |

Compose publishes these ports on **127.0.0.1 only**, and all must be free. Redis and PostgreSQL require passwords.

| Port | Service |
|---|---|
| 8080 | gateway (webhooks) |
| 6379 | redis |
| 5432 | postgres |
| 8081 | api (read-only) |
| 3000 | dashboard |

Commands are for **Git Bash on Windows**. On Linux they are the same unless noted; macOS has not been tried. [PowerShell](#powershell) differences are listed below.

### Clone, configure, run

~~~bash
git clone https://github.com/AlyMohamedd/reviewloop.git
cd reviewloop
cp .env.example .env
docker compose up -d --build
~~~

If you already have a `.env`, do not copy over it: see [Upgrading](#upgrading-from-milestone-1). The copied `.env` works as it is for receiving and reviewing; the [dashboard](#dashboard) and API need you to set a token first.

| Variable | Example value | Meaning |
|---|---|---|
| `WEBHOOK_SECRET` | `change-me` | Shared HMAC secret. If empty, every webhook is rejected. **Replace it before the gateway is reachable by anyone else.** |
| `REDIS_URL` | `redis://redis:6379/0` | The Compose Redis |
| `REDIS_PASSWORD` | `change-me-redis` | Required. See [Redis password](#redis-password) |
| `POSTGRES_PASSWORD` | `change-me-postgres` | Required. See [Database](#database) |
| `POSTGRES_HOST`, `_PORT`, `_USER`, `_DB` | empty | Empty: `postgres`, 5432, `reviewloop`, `reviewloop` |
| `DASHBOARD_TOKEN` | `change-me-dashboard` | Bearer token of the read-only API and the dashboard's token entry (for scripts and tests). **Empty, or anything starting `change-me`, counts as no token**: the token is refused. See [Dashboard](#dashboard) |
| `GITHUB_TOKEN` | empty | Needed to read real pull requests and to post comments, unless a GitHub App is set up (below) |
| `GITHUB_APP_ID` | empty | The GitHub App's ID. With its private key, the worker acts as the app. **Which mode wins:** app ID and key set means the app, and `GITHUB_TOKEN` is not used even if set; only `GITHUB_TOKEN` means the token; neither means dry run on the built-in sample. An ID without a readable key, or a key without an ID, stops the worker at startup with a clear message and never falls back to the token. Owner steps: [docs/07-github-app-todo.md](docs/07-github-app-todo.md) |
| `GITHUB_APP_PRIVATE_KEY_PATH` | empty | Host path of the app's `.pem` (forward slashes, also on Windows: `C:/Users/me/keys/app.pem`). Mounted **read-only into the worker container only**, at `/run/secrets/github-app.pem`; no container gets it as a variable. Empty mounts the committed empty file `secrets/github-app-key-placeholder.pem`, which means "no key" |
| `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, `SESSION_SECRET`, `DASHBOARD_ALLOWED_LOGINS` | empty | Dashboard login with GitHub (M2-GA-2). Only the `api` gets them. Without a client ID, a client secret and a `SESSION_SECRET` of 16+ characters that does not start `change-me`, the login is off and the API starts anyway. `DASHBOARD_ALLOWED_LOGINS` is comma separated, case-insensitive; empty means nobody |
| `ANTHROPIC_API_KEY` | empty | Empty means the stub reviewer: no model is called |
| `REVIEW_PROVIDER` | empty | `stub`, `claude` or `gemini`. Empty: Claude if `ANTHROPIC_API_KEY` is set, otherwise the stub. See [Reviewer providers](#reviewer-providers) |
| `GEMINI_API_KEY` | empty | Used only with `REVIEW_PROVIDER=gemini`. **Free tier: read the [privacy warning](#reviewer-providers)** |
| `GEMINI_MODEL` | empty | Overrides the default Gemini model (`gemini-3.5-flash-lite`) |
| `REVIEW_DRY_RUN` | `true` | Only `false` posts comments |

With the defaults, the worker does not call GitHub or Claude. It reviews a made-up diff ([worker/sample_diff.py](worker/sample_diff.py)) with a stub that returns a fixed result, and logs the comment it would have posted. After editing `.env`, run `docker compose up -d` again.

Check the stack:

~~~bash
docker compose ps
curl -s http://127.0.0.1:8080/healthz   # {"status":"ok"}
curl -s http://127.0.0.1:8080/readyz    # {"status":"ready"} when Redis answers
docker compose logs -f gateway worker   # Ctrl+C stops following; also: api, dashboard
~~~

Right after `up`, the first `curl` may need a few seconds before the gateway answers.

### Which service gets which variable

`docker-compose.yml` names the variables of each service; no container receives the whole of `.env`.

| Service | Variables |
|---|---|
| `gateway` (faces the internet) | `WEBHOOK_SECRET`, `REDIS_URL`, `REDIS_PASSWORD` |
| `worker` | `REDIS_URL`, `REDIS_PASSWORD`, `GITHUB_TOKEN`, `GITHUB_APP_ID`, `REVIEW_PROVIDER`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `REVIEW_DRY_RUN`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_DB`, and the file mount of `GITHUB_APP_PRIVATE_KEY_PATH` (read-only, at `/run/secrets/github-app.pem`) |
| `api` | `DASHBOARD_TOKEN`, `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, `DASHBOARD_ALLOWED_LOGINS`, `SESSION_SECRET`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_DB` |
| `redis` | `REDIS_PASSWORD` (as `REDISCLI_AUTH`) |
| `postgres` | `POSTGRES_PASSWORD`, `POSTGRES_USER`, `POSTGRES_DB` |
| `dashboard` | none |

**Your shell now wins over `.env` for all of these.** A variable exported in the shell that runs `docker compose` is used instead of the line in `.env`, even when it is empty. Check for leftovers, especially `GITHUB_TOKEN`, `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `ANTHROPIC_API_KEY` and `GEMINI_API_KEY`, which other tools often export: an exported `ANTHROPIC_API_KEY` makes the worker call Claude (unless `REVIEW_PROVIDER` says otherwise), and an exported `GITHUB_TOKEN` is used to read pull requests. `unset NAME` (PowerShell: `Remove-Item Env:NAME`) returns to `.env`.

**Other variables reach no container.** If you relied on adding one to `.env` (for example `HTTPS_PROXY` for the worker), name it under that service's `environment` in a `docker-compose.override.yml`.

A test (`go test ./...` in `gateway/`, also in CI) fails if a service in `docker-compose.yml` gets a variable not in this table, loses one, or uses `env_file`. It does not check an override file of your own.

### Upgrading from Milestone 1

**Add `POSTGRES_PASSWORD` to an existing `.env` first.** Until you do, every `docker compose` command in this folder, including `ps`, `logs` and `down`, fails with `required variable POSTGRES_PASSWORD is missing a value`.

~~~
POSTGRES_PASSWORD=<a password of your choice>
DASHBOARD_TOKEN=<output of: openssl rand -hex 32>
~~~

`DASHBOARD_TOKEN` is optional; without it the stack runs and the dashboard cannot sign in. Then run `docker compose up -d --build`. Jobs processed before the upgrade are not added to the records.

### Dashboard

Two ways to sign in; either opens the whole dashboard.

**With GitHub** (needs the registered GitHub App, [docs/07](docs/07-github-app-todo.md)):

1. In `.env` set `GITHUB_APP_CLIENT_ID` and `GITHUB_APP_CLIENT_SECRET` (the app's OAuth client ID and a client secret), `DASHBOARD_ALLOWED_LOGINS` (your GitHub login, or several separated by commas; upper or lower case) and `SESSION_SECRET` (for example `openssl rand -hex 32`; at least 16 characters, not starting `change-me`).
2. Run `docker compose up -d` (with `--build` the first time).
3. Open exactly <http://127.0.0.1:3000> (not `localhost`: the app's registered callback is `http://127.0.0.1:3000/auth/callback`, and the sign-in cookie only comes back to the same host name) and click **Sign in with GitHub**. After you authorize, you return to the dashboard, which shows who you are. **Sign out** ends the session.

**With the token** (scripts and tests; the fallback): set `DASHBOARD_TOKEN` as above (plain ASCII; empty or `change-me...` counts as no token), open the page and enter it. It is kept in the tab's `sessionStorage`.

How login works and what it limits:

- Only logins in `DASHBOARD_ALLOWED_LOGINS` get in; any other GitHub account gets a plain 403 page. The list is read when the `api` container starts: removing a login and running `docker compose up -d` revokes its sessions at once (the list is checked on every request), but sessions are not revoked while the old list is still running.
- The session is a cookie named `rl_session`: your login, an expiry (8 hours) and an HMAC-SHA256 signature made with `SESSION_SECRET`. It is `HttpOnly` (the page cannot read it) and `SameSite=Lax`, with **no `Secure` flag, because the dashboard is plain http on 127.0.0.1** (a Secure cookie would never be sent back). Anyone who can read the traffic on this machine can copy it. Changing `SESSION_SECRET` ends every session.
- Your GitHub token is used once, to ask who you are, and then dropped: never stored, logged or sent to the browser. Only the login name is kept in the cookie.
- Sign-out is a POST with a header that a form on another site cannot send, and the cookie is `SameSite=Lax`, so another site cannot sign you out; a plain link to `/auth/logout` is refused (405). Nothing else changes anything: the API is GET only and sends no CORS headers.
- The API makes at most two calls to GitHub per sign-in, each with a 5 second limit. If GitHub is unreachable, sign-in fails with a generic message; the token entry still works.
- There is no limit on sign-in attempts, no TLS and no "remember me"; one session lasts 8 hours and is not extended.

It shows totals, the jobs newest first (20 to a page) and, for each job, its status and error, the review summary and findings, and any failed or dropped files. It is read-only and does not refresh by itself: reload the page. The token is kept in the tab's `sessionStorage` until you sign out or close the tab; a refused token, or an ended session, returns you to the sign-in form.

A job appears once an attempt's outcome is decided, so queued and running jobs are not listed. To see a first record, run the [smoke test](#smoke-test). Its review is of the built-in sample diff, has no findings and is marked "not posted".

The page reads the [API](worker/README.md#api), which can also be called directly on 127.0.0.1:8081 with `Authorization: Bearer <token>`.

**Redis version and licence.** Compose, the Helm chart, CI and the tests all run `redis:8-alpine`; a test (`gateway/internal/composecheck`) fails if one of them uses another tag. Redis 8 is offered under a choice of licences, including the AGPLv3; ReviewLoop only runs the unmodified official image and does not distribute it. If that does not suit you, use a managed Redis (see docs/09-deploy.md) or a compatible server and change the one tag everywhere the test names.

### Redis password

Redis refuses commands without `REDIS_PASSWORD`, and Compose gives the same value to Redis, the gateway and the worker. The example value is public: it is enough while the ports are reachable only from your own machine, but replace it, for example with the output of `openssl rand -hex 32`, if others use this machine.

**If your `.env` is older than this setting**, add one line to it and leave `REDIS_URL` as it is, then run `docker compose up -d --build`:

~~~
REDIS_PASSWORD=<a password of your choice>
~~~

Until you do, every `docker compose` command, including `ps`, `logs` and `down`, stops with `required variable REDIS_PASSWORD is missing a value`. The same happens if the value is empty. There is no way to run the Compose stack without a password.

**Characters.** Any printable characters; tabs, line breaks and other control characters make the Redis container exit with a message. Letters and digits can be written as they are. Compose reads `.env`, and unquoted or in double quotes it treats `$` as the start of a variable; unquoted, ` #` starts a comment and surrounding spaces are dropped. So put anything else in single quotes, with `\'` for a single quote inside: `REDIS_PASSWORD='pa$$ word #1'`. A `REDIS_PASSWORD` set in your shell overrides the one in `.env`.

**Changing it:** edit `.env` and run `docker compose up -d`, which recreates the containers.

**`REDIS_URL`.** The gateway and worker use `REDIS_PASSWORD` as written, with no URL escaping, when the URL has no password. A password inside the URL (`redis://:password@host:6379/0`, percent-encoded) wins over `REDIS_PASSWORD`, so for the Compose Redis leave it out. Compose requires `REDIS_PASSWORD` even if `REDIS_URL` points at another server; put that server's password in the URL. Outside Compose `REDIS_PASSWORD` may be empty, for a Redis without a password.

**Where it can be read.** It is kept in plain text in `.env`, and it is in the environment of the Redis (as `REDISCLI_AUTH`), gateway and worker containers, so anyone who can use Docker on this machine can read it with `docker inspect` or `docker compose config`. It is not in the containers' commands or process arguments, and the services do not log it.

Inside the Redis container `redis-cli` authenticates by itself. From the host, set `REDISCLI_AUTH` for your own client rather than passing the password with `-a`.

### Database

Compose also runs PostgreSQL on 127.0.0.1:5432, with its data in the named volume `postgres-data`. The worker creates the tables from [worker/migrations](worker/migrations) at startup, in the background: while the database is down it logs a warning, retries, and keeps processing jobs. The worker records each job and its review there after the job's outcome is decided ([worker/README.md](worker/README.md) says what is kept and when a record can be lost).

**If your `.env` is older than this setting**, add this line to it before any `docker compose` command, which otherwise stops with `required variable POSTGRES_PASSWORD is missing a value`:

~~~
POSTGRES_PASSWORD=<a password of your choice>
~~~

The quoting rules under [Redis password](#redis-password) apply. **Postgres reads the password only when it creates the volume.** Changing it in `.env` later does not change it in the database, and the worker is then refused. Change it in both places (`docker compose exec postgres psql -U reviewloop -c '\password'`, then `.env` and `docker compose up -d`), or erase the data with `docker compose down -v`, which erases Redis too. `POSTGRES_USER` and `POSTGRES_DB` likewise take effect only on a new volume. The password is in the environment of the `postgres`, `worker` and `api` containers. Anyone who can use Docker here can read it; it is not in their commands or process arguments.

The `api` service reads these records, and also applies the migrations at startup.

### Smoke test

~~~bash
bash scripts/smoke.sh
~~~

It sends a signed webhook, sends it again (expecting `duplicate`), and waits up to 30 seconds for exactly one review log line:

~~~
signing with openssl (secret from the running gateway)
delivery ID: smoke-1796096957-850-100476239
gateway: 202 queued
gateway: 200 duplicate
PASS: one review logged for smoke-1796096957-850-100476239 after 10s; the duplicate was ignored
~~~

It refuses to run if the worker is in live mode or has a token or API key. See [scripts/README.md](scripts/README.md).

### Stop

~~~bash
docker compose down
~~~

This removes the containers and keeps the data: the queue, the dead letters, the dedupe keys and the records are still there after the next `up`. To erase them as well, see [Data and durability](#data-and-durability).

### Data and durability

Redis runs with an append-only file (`appendonly yes`, `appendfsync everysec`) in the named volume `redis-data`, mounted at `/data`. Compose names the volume after the project, which is the folder name by default, so a clone in `reviewloop` uses `reviewloop_redis-data`. PostgreSQL keeps the records in `reviewloop_postgres-data`.

The points below about what is kept and lost are about Redis, except where they name records.

**What is kept.** Everything in Redis survives `docker compose down` then `up`, `docker compose restart redis`, a recreated container, and killing the Redis process (`docker compose kill redis`; start it again with `docker compose up -d`, as Redis has no restart policy): jobs that were queued, jobs that were taken but not finished (they are redelivered after 60 idle seconds, and their attempt count is kept), `reviews:dead`, and the dedupe keys with their remaining 24 hour expiry. While the stack is down, time still passes for the expiry. Jobs queued while the worker is stopped are processed when it starts. The records that were written likewise survive `docker compose down` then `up` and a killed PostgreSQL (start it again with `docker compose up -d`); while it is down, jobs are still processed, and their records are lost. `bash scripts/test-durability.sh` checks all of this; a failure of the machine itself was not tried.

**What can still be lost.**

- **About the last second of writes** if the machine itself fails (power cut, a crash of the machine or of Docker Desktop's virtual machine, or the disk becoming unavailable), because the file is flushed to disk once a second. Redis can wait up to two seconds if the disk is slow. Killing only the Redis process loses nothing in practice. The loss can be a job whose webhook was answered 202, an acknowledgement (the job then runs again; in a live run it first looks for its own comment, so [a second one is unlikely](#known-limitations)), or a dedupe key (a redelivered webhook is then queued again). `appendfsync always` would close the gap, at a large cost in speed; it was not chosen. A job is never half written: the gateway writes its dedupe key and the job in one script.
- Everything, if the volume is removed (below), if the project name changes (a different folder name or `COMPOSE_PROJECT_NAME` means a different, empty volume; the old one is still there), or if the disk is lost. This is a local development setup with no backup.
- Redis refuses to start if the file is damaged in the middle (a damaged end is cut off). Then restore from a copy, or wipe it as below. This was not tried.

**Records can be lost** even though the job itself succeeded, because they are written after the job's outcome is decided and nothing retries them:

- the worker or machine stops between the acknowledgement and the write;
- the database is down or hangs at that moment (also in the first seconds after `up`);
- too many writes are waiting (more than 100 queued, or 3 abandoned ones still hanging), or the worker stops and cannot write them within 5 seconds;
- the `postgres-data` volume is removed (`docker compose down -v`), the project name changes, or the disk is lost. There is no backup.

A lost record is usually logged as a warning; a crash leaves none. Records are never deleted by the application.

**Disk and memory.** Nothing is trimmed: finished jobs stay in `reviews:jobs` after the acknowledgement, and only the dedupe keys expire (after 24 hours). Measured with 10,000 finished jobs of the usual shape plus their dedupe keys: about 4 MB in the append-only file and about 3 to 4 MB of Redis memory, roughly 0.4 KB per job. The file is rewritten automatically once it has doubled (above 64 MB), but that only drops overwritten data, so it does not remove finished jobs. Redis loads the whole file into memory at every start. At a few hundred pull requests a day this is harmless for a long time; trimming is not implemented.

**Wiping the data on purpose.**

~~~bash
docker compose down -v   # removes the containers, the network and the redis-data and postgres-data volumes
~~~

This cannot be undone and discards the queue, the dead letters, the dedupe keys and every record, and touches only this project's volumes. To keep the stack running, `docker compose exec -T redis redis-cli FLUSHALL` empties Redis instead (the worker recreates its group by itself).

**Upgrading from the version with no volume.** The old Redis kept its data in an anonymous volume, which the new Compose file does not use, so **after the first `docker compose up -d` Redis is empty**: queued jobs, dead letters and dedupe keys from before are not carried over. The old volume is left behind, unused. Before upgrading, let the queue finish (`docker compose exec -T redis redis-cli XPENDING reviews:jobs reviewers` should show 0) and keep a copy of any dead letters you want: `docker compose exec -T redis redis-cli XRANGE reviews:dead - + > dead-letters.txt`. Leftover anonymous volumes show up in `docker volume ls` with a long hexadecimal name; check with `docker volume inspect` before removing any.

**File ownership.** The Redis image starts as root, changes the owner of everything in `/data` to its `redis` user, and then runs Redis as that user, so a volume created by an older or different setup works too. The files are readable only by that user.

### PowerShell

`git`, `cp`, `cd` and the `docker compose` commands work as written. The differences:

| Git Bash | PowerShell |
|---|---|
| `bash scripts/smoke.sh` | `& "C:\Program Files\Git\bin\bash.exe" scripts/smoke.sh` (adjust if Git is installed elsewhere). Plain `bash` may start WSL, where the script fails unless Docker's WSL integration is on. |
| `curl` | `curl.exe` (in Windows PowerShell, `curl` is an alias for `Invoke-WebRequest`) |
| `... \| grep text`, `... \| grep -E "a\|b"` | `... \| Select-String text`, `... \| Select-String "a\|b"` |
| `NAME=value command` | `$env:NAME = "value"`, then the command, then `Remove-Item Env:NAME` |

## Demo

### Trial on a test repository

Three pull requests with deliberately planted bugs, on a throwaway repository, delivered by real GitHub webhooks through a tunnel and reviewed by `gemini-3.5-flash-lite` (2026-12-16). **One run per pull request, scored by hand**, so treat the numbers as a first measurement, not a benchmark.

| Pull request | Queued to done | Findings | Planted bugs found | Missed |
|---|---|---|---|---|
| Small inventory tool (2 files) | 8.9 s | 5 | 4 of 4 | none |
| Shop service (6 files, 9 KB) | 67 s, including one retry after Gemini answered 503 | 20 | 14 of 18 | a discount not divided by 100, predictable session tokens, a login crash on an unknown email, a cleanup that deletes the wrong files |
| Generated catalog (over the 200 KB cap) | 5.7 s | 3 | 2 of 2 in the reviewed files | 2 more were in files the cap left out, which the comment names |

It found the planted injection, `eval`, `pickle`, path traversal and authorisation bugs: 9 of 10 security bugs across the three, missing only the predictable tokens. **It is weaker on logic bugs, especially in larger changes**: on the 18-bug pull request it missed 3 logic bugs, and before large diffs were split into several calls it found only 6 of the 18. No finding was judged a false positive. Do not read a quiet review as a clean one.

One comment exactly as posted (small inventory tool, live run, first three of its five findings):

````markdown
## ReviewLoop review

Review by Gemini (gemini-3.5-flash-lite). It is automated, can be wrong and does not replace a human review.

```text
The PR adds a SQLite inventory tool with a potential SQL injection vulnerability,
off-by-one errors in list slicing, missing error handling for missing items and
command-line arguments, and potential resource leaks.
```

### Findings (5)

**1. error** in `inventory.py`, line 19

```text
SQL injection vulnerability: string concatenation is used to build the query instead of
parameterized queries.
```

**2. warning** in `inventory.py`, line 30

```text
Off-by-one error: the loop range `range(len(rows) - n, len(rows) - 1)` misses the last
item and can cause IndexError if `n` is larger than the number of rows.
```

**3. warning** in `inventory.py`, line 24

```text
Missing error handling: `find_item` can return None if the item is not found, causing a
TypeError when accessing indices in `item_value`.
```
````

A push gives the pull request a new head commit, and the worker updates its one comment in place with the new review (ticket G-05; the trial above ran before that, when each push added a comment). Reopening without a new commit changes nothing.

### Without any accounts

A signed webhook becoming a review, captured from the stack started as above (Git Bash, with the example secret). The lines starting with `$` are the commands; the output is trimmed, with `...` marking removed fields.

~~~console
$ delivery=demo-$(date +%s)
$ sig=$(openssl dgst -sha256 -hmac change-me scripts/fixtures/pull_request.opened.json | awk '{print $NF}')
$ send() { curl -sS -w ' %{http_code}\n' http://127.0.0.1:8080/webhooks/github \
    -H 'Content-Type: application/json' -H 'X-GitHub-Event: pull_request' \
    -H "X-GitHub-Delivery: $delivery" -H "X-Hub-Signature-256: sha256=$sig" \
    --data-binary @scripts/fixtures/pull_request.opened.json; }
$ send; send
{"status":"queued"}
 202
{"status":"duplicate"}
 200
$ docker compose logs --no-log-prefix gateway | grep "$delivery"
{"time":"2026-12-01T03:49:23.150659814Z","level":"INFO","msg":"job queued","delivery_id":"demo-1796096962","repo":"rl-fixture-org/widget-service","pr_number":42,...}
{"time":"2026-12-01T03:49:23.294615263Z","level":"INFO","msg":"duplicate delivery","delivery_id":"demo-1796096962"}
$ docker compose logs --no-log-prefix worker | grep "$delivery"
{"time": "2026-12-01T03:49:23.150Z", "level": "INFO", "msg": "job started", ..., "delivery_id": "demo-1796096962", ..., "attempt": 1}
{"time": "2026-12-01T03:49:23.151Z", "level": "WARNING", "msg": "using the built-in sample diff, not the pull request's diff: dry run without GITHUB_APP_ID or GITHUB_TOKEN, so GitHub was not called", ...}
{"time": "2026-12-01T03:49:23.151Z", "level": "INFO", "msg": "diff ready", ..., "diff_bytes": 276, "files": 1, "omitted_files": 0, "truncated": false, "sample": true}
{"time": "2026-12-01T03:49:23.153Z", "level": "INFO", "msg": "review ready", ..., "reviewer": "stub", "findings": 0, "truncated": false, "sample": true}
{"time": "2026-12-01T03:49:23.153Z", "level": "INFO", "msg": "dry run: review comment not posted", ..., "body": "## ReviewLoop review\n\n**Sample review:** this is about ReviewLoop's built-in sample diff, not about this pull request.\n\n**Stub review: no model was called** and the changes were not reviewed.\n\n..."}
{"time": "2026-12-01T03:49:23.154Z", "level": "INFO", "msg": "job completed", ..., "attempt": 1}
~~~

The fixture is hand-built to look like a GitHub delivery. It was not recorded from GitHub, and its repository is made up. Replace `change-me` if you changed the secret.

## Tests

No test calls the real GitHub, Anthropic or Google API. The gateway and worker suites need Docker running, because they test against a real Redis.

### Gateway (Go)

~~~bash
cd gateway
go test -count=1 ./...
cd ..
~~~

[testcontainers-go](https://golang.testcontainers.org/) starts throwaway `redis:8-alpine` containers and removes them. The Compose stack does not need to be running.

### Worker (Python)

~~~bash
cd worker
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Linux: python3 -m venv, then .venv/bin/python
.venv/Scripts/python -m pytest
cd ..
~~~

The same commands work in PowerShell. `python` must be Python 3.12; on Windows, `py -3.12 -m venv .venv` selects it explicitly. The tests take a few minutes.

The tests that start a real worker process wait for its `worker started` log line for up to 120 seconds before they time the job itself, because importing the Anthropic SDK took 12 to 13 seconds on a slow Windows machine. A process that exits or never becomes ready fails the test at once or after that wait, and the failure message shows its output.

By default the tests start a `redis:8-alpine` container with the docker CLI and remove it afterwards. The password tests always start a second, password-protected one, and are skipped if there is no docker CLI. To use another server for the other tests, set `TEST_REDIS_URL`. It **must be disposable**, since the tests delete `reviews:jobs` and `reviews:dead`; do not point it at the Compose Redis.

~~~bash
docker run -d --rm --name reviewloop-test -p 127.0.0.1:6380:6379 redis:8-alpine
cd worker
TEST_REDIS_URL=redis://127.0.0.1:6380/0 .venv/Scripts/python -m pytest   # PowerShell: see the table above
cd ..
docker stop reviewloop-test
~~~

The database tests need a Postgres and are **skipped** unless `TEST_DATABASE_URL` is set (CI sets it). The server must be disposable; each test creates and drops a database of its own on it:

~~~bash
docker run -d --rm --name reviewloop-test-pg -p 127.0.0.1:5433:5432 -e POSTGRES_PASSWORD=test-only postgres:17-alpine
cd worker
TEST_DATABASE_URL=postgresql://postgres:test-only@127.0.0.1:5433/postgres .venv/Scripts/python -m pytest
cd ..
docker stop reviewloop-test-pg
~~~

On Windows one test (SIGTERM to another process) is skipped.

### Dashboard

~~~bash
cd dashboard
npm ci
npm test
npm run build   # type check and production build
cd ..
~~~

The component tests use a fake `fetch`; they do not call the API.

### Scripts and CI

- `bash scripts/test-scaffold.sh` checks that the stack starts, that its ports are bound to 127.0.0.1 only, that Compose requires both passwords and that Redis refuses commands without one. It does not test the database password, the API token or the dashboard page. It uses your `.env` (a throwaway password if there is none) and ends with `docker compose down`.
- `bash scripts/test-smoke.sh` tests the smoke script against its own Compose project. Stop your stack first. It last passed with G-04. It leaves that project's volumes behind.
- `bash scripts/test-durability.sh` checks that jobs, dedupe keys, dead letters and records survive `down`/`up`, a killed Redis and a killed PostgreSQL. It takes about three minutes. It builds and runs its own, newly named Compose project (`rl-g06-...`), refuses a live or tokened worker like the smoke test, and at the end removes that project and its volumes (`down -v`). Your stack and volumes are not touched, but stop the stack first: the ports are the same, and it refuses to run while one is in use.
- [CI](.github/workflows/ci.yml) runs on every push and pull request: it builds, vets and tests the gateway, runs the worker tests with Redis and PostgreSQL, and tests, type checks and builds the dashboard. It does not build the Docker images or run these scripts.

## Architecture

~~~
GitHub
  |  pull_request webhook (signed)
  v
Gateway (Go) :8080
  |  verify HMAC -> filter events and drafts -> one Redis script:
  |  SET dedupe:<delivery-id> NX (24 h) + XADD
  v
Redis stream reviews:jobs, consumer group "reviewers"
  |  XREADGROUP (new jobs), XAUTOCLAIM (pending and idle over 60 s)
  v
Worker (Python), one job at a time
  |  1. fetch the diff ------------------> GitHub API   (or the built-in sample)
  |  2. review it and check the schema --> Claude API   (or the stub)
  |  3. post the comment ----------------> GitHub API   (dry run: log it)
  |  4. XACK, only if 1-3 succeeded
  |
  +-- third attempt fails --> reviews:dead (copy + XACK in one script)
  |
  |  after each attempt's outcome: write the record (separate thread)
  v
PostgreSQL :5432 (jobs, reviews, findings)
  ^
  |  read-only queries, bearer token
API (Python) :8081
  ^
  |  /api forwarded
Dashboard (React, served by nginx) :3000 <--- browser
~~~

| Folder | What it is |
|---|---|
| [gateway/](gateway/README.md) | Webhook receiver in Go: signature check, filtering, deduplication, enqueue |
| [worker/](worker/README.md) | Queue consumer in Python: diff, review, comment, records. Also the read-only API (`api.py`, the same image) |
| [dashboard/](dashboard) | React and TypeScript page over the API |
| [scripts/](scripts/README.md) | Smoke test and checks |

Everything runs locally with Docker Compose. The gateway, worker and API write JSON logs, and every log line about a job carries its `delivery_id`.

## Design decisions

**Why Redis Streams.** The queue needs to keep a job until a worker confirms it, hand an abandoned job to another attempt, and count attempts. Consumer groups provide this: a pending list, `XACK`, `XAUTOCLAIM` and a delivery count. Redis is a single small service to run locally, and it also holds the dedupe keys, so one Lua script can write the key and the job together. The cost: durability is only as good as the Redis persistence setup, which here is an append-only file flushed every second (see [Data and durability](#data-and-durability)), and the script needs a single Redis server, not Redis Cluster. Kafka is to be [reconsidered](docs/01-intent.md) in Milestone 3.

**Gateway limits: refuse, do not queue.** The webhook body is read into memory before the signature can be checked, so anyone who can reach the port can make the gateway allocate up to 25 MiB per request. The gateway therefore keeps a budget for the memory held by bodies being read (`bodyBudget` in `gateway/limiter.go`, **128 MiB**, a constant, not an environment variable). A request reserves its declared `Content-Length` (25 MiB if the length is not declared, which is the case for chunked uploads) before reading any of the body and releases it when the handler ends, including after an error, a panic, a disconnect or a read timeout. The body is read into one buffer of exactly that size, so the reservation is the memory held. A request that does not fit gets **503** `{"status":"busy"}` with `Retry-After: 1`, at once and without reading its body; nothing is queued and no dedupe key is written. A declared length over 25 MiB gets **413** without reading the body, as before.
- **Why 128 MiB.** Five bodies of the maximum size. GitHub caps deliveries at 25 MiB and a normal one is a few tens of KiB, so the budget admits thousands of real webhooks at once and only runs out under abuse or a burst of very large payloads. Measured, a gateway under this load used up to about 180 MiB of container memory (see below), so a container limit of 256 MiB is enough. Changing the constant needs a rebuild.
- **Why refuse instead of wait.** GitHub does not redeliver a failed delivery, so a legitimate webhook that is refused is lost unless someone redelivers it. Waiting would not save it: a waiting request keeps its connection, and with the budget held by slow uploads it would only time out later, so refusing fast gives the sender the answer sooner and holds nothing. 503 with `Retry-After` was chosen over 429 because the refusal is about the gateway's load right now, not about this client's rate. In normal use a legitimate webhook is refused only if large uploads (over 1 MiB each) already hold the budget, and the last 8 MiB are reserved for bodies of 1 MiB or less, so a flood of big unsigned uploads does not keep normal webhooks out. A webhook larger than 1 MiB can still be refused during such a flood.
- **Slow senders.** A request holds its reservation only while its body is being read. The server's `ReadTimeout` is 10 seconds and runs until the whole request, body included, has been read (`ReadHeaderTimeout` is 5 seconds), so a client that stalls keeps its reservation for at most 10 seconds and then loses it. This is tested with a real server and a short timeout.
- **Memory after the read.** The reservation is held until the handler returns, which covers decoding. Unsigned and wrongly signed bodies are never decoded. A correctly signed body is decoded into a small structure, but a very large string inside it is copied once, so a signed request (someone who has the webhook secret) can take up to about twice its reservation. That is not bounded by the budget.
- **What the budget does not bound.** Go's garbage collector does not give freed memory back at once, so the container's memory can stay above the budget for a while after a burst (measured: about 165 to 180 MiB with a 128 MiB budget, not growing over repeated bursts). The number of connections and goroutines (each holds a few KiB of buffers, plus up to 1 MiB of headers), and the headers themselves, are not bounded by the limiter; see [Known limitations](#known-limitations).
- **Measured** on the compose stack (Windows, Docker Desktop, curl uploads of a 20 MiB body, each limited to 5 MB/s, 50 at once, no signature): without the limit (the code before this change) the gateway container went to over 1.0 GiB; with it, 6 uploads were admitted (and got 401), 44 were refused with 503, and the container stayed at 165 to 182 MiB (idle: 4 MiB), also after five bursts in a row. `/healthz` and `/readyz` answered 200 during the burst and a signed webhook was accepted (`scripts/smoke.sh` passed) afterwards.

**Why acknowledge only after processing succeeds.** The worker sends `XACK` only after the diff was fetched, the review passed the schema and the comment was posted (or, in dry run, logged), or, in a live run, the comment was already about the same head commit, or the job was for an older head than the pull request now has and a comment exists. A failure or a crash leaves the job pending, and it is claimed again once it has been idle for over 60 seconds. After 3 attempts it is copied to `reviews:dead` with the error and then acknowledged, which is the one case where a job that did not succeed is acknowledged. This is at-least-once processing: a job is not dropped because a worker died, but it can run twice, so [a comment can be posted twice](#known-limitations).

**Why records are written after the outcome.** The database must never delay, fail or repeat a job, and the job has to end inside the 60 second reclaim time. So the record is handed to a separate thread only after the acknowledgement, dead-letter or failure. The price is that [a record can be lost](#data-and-durability). The diff is not stored; token-like strings in stored text are replaced first, which is a safeguard and not a guarantee.

**Why dry run is the default.** Posting a comment is visible to other people and hard to take back, so it has to be switched on deliberately. Only `REVIEW_DRY_RUN=false` (any case) posts; unset, empty or a typo is a dry run. Without a token, a dry run also needs no network access to GitHub. Dry run only stops posting: **with `ANTHROPIC_API_KEY` set, diffs are still sent to Claude and billed, and with `REVIEW_PROVIDER=gemini` and `GEMINI_API_KEY` set they are still sent to Google (on the free tier, which may use them to improve its products).**

## Reviewer providers

`REVIEW_PROVIDER` picks the reviewer. Every reviewer returns the same review and goes through the same schema check, repair retry, 40 second job deadline and comment format. The comment says who reviewed: `Review by Claude (<model>)`, `Review by Gemini (<model>)` or `Review by stub`.

| `REVIEW_PROVIDER` | Reviewer | Needs |
|---|---|---|
| empty or unset | Claude if `ANTHROPIC_API_KEY` is set, otherwise the stub (as before) | |
| `stub` | Fixed result, no model, even if a key is set | |
| `claude` | Claude (Anthropic Messages API) | `ANTHROPIC_API_KEY` |
| `gemini` | Google Gemini (`generateContent`) | `GEMINI_API_KEY`, optionally `GEMINI_MODEL` |

A `GEMINI_API_KEY` alone does nothing: the worker warns and ignores it unless `REVIEW_PROVIDER=gemini`, so a key left in `.env` cannot send diffs to Google by accident. An unknown provider, or `claude` or `gemini` without its key, stops the worker at startup with a message that never shows a key. Compose's `restart: unless-stopped` then restarts the worker again and again (Docker waits longer each time, up to about a minute), so the stack shows the worker as restarting and `docker compose logs worker` shows the message each time; fix `.env` and run `docker compose up -d`. `scripts/smoke.sh` stops with "the worker is not running".

**Gemini.** `GEMINI_API_KEY` comes from the environment and is sent in the `x-goog-api-key` header, never in a URL; it is not logged, and the worker's log redaction covers it. The request goes only to `https://generativelanguage.googleapis.com/v1beta/models/<model>:generateContent`, and redirects are not followed. `GEMINI_MODEL` takes a model ID such as `gemini-3.6-flash`; the default is `gemini-3.5-flash-lite`, the only model that answered in time in a first trial (`gemini-3.8-flash` did not answer and `gemini-3.6-flash` took over 70 seconds, one sample each), and model names change often, so check [Google's list](https://ai.google.dev/gemini-api/docs/models) if a model is "not found". Thinking is set to `low` on `gemini-3*` models. Google's documentation now calls `generateContent` a legacy API and recommends its newer Interactions API; this worker still uses `generateContent`, which the documentation still describes.

An HTTP 429 (rate limit or quota), a 5xx or a network error fails that call at once, with the `Retry-After` value in the log line `gemini request failed`. The worker makes one request per call (two if the first reply was invalid) and never sleeps or loops inside a job. A blocked prompt, a reply stopped for safety or recitation, or a missing answer also fails that call; a reply cut off at the length limit or with no text gets the one repair request.

**Larger diffs are reviewed in several calls.** Files share a call while they fit in 4 KB together, and a larger file goes alone; if that would take more than 8 calls, the limit is raised, so a 200 KB diff still takes at most 8 (up to 16 requests with repairs, per attempt). At most 3 requests are open at once. The findings are merged into the one comment, most severe first. Each call sees only its own files, so **a bug that needs two files to be seen can be missed**.

**When some calls fail** (an error, an invalid reply, or no answer by the job's deadline), the job fails and the queue retries the whole review while attempts remain (3 in all, about 60 seconds apart; nothing sleeps inside the job). A later attempt in which every call succeeds posts the full review. Only on the last attempt is a partial review posted (or logged in a dry run): it holds the findings of the calls that succeeded, says it is incomplete and names the files that were not reviewed. After a 429 no further call is started in that attempt. Files left out by the 200 KB cap are not failed calls and cause no retry. If every call fails on the last attempt, the job is dead-lettered with **no comment, even if an earlier attempt had reviewed some files**: nothing is kept between attempts. Each retry reviews every file again, so it costs more of the free tier's request quota (up to 24 requests per job, 48 with repairs). A partial comment counts as posted: the same head commit is not reviewed again. To get a full review, delete the comment and close and reopen the pull request, or push a new commit.

**Free Gemini tier and privacy.** On Google's free tier ("unpaid services"), Google may use submitted prompts and responses to improve its products and machine learning, and human reviewers may read them (Google's Gemini API terms, effective 2026-03-23, and the pricing page's "used to improve our products" row: yes for free, no for paid). The diff is your source code, so **use a Gemini key only on public or throwaway repositories.** Dry run does not help: with `GEMINI_API_KEY` set and `REVIEW_PROVIDER=gemini`, every diff is still sent to Google, and with a `GITHUB_TOKEN` that is the real pull request's diff.

## Connecting a real GitHub repository

> **Lightly tested.** This has been run on one test repository with real GitHub, the Gemini API and a `cloudflared` quick tunnel. The Anthropic API has never been called. Try it on a test repository first.

This section uses a repository webhook and a personal access token. A GitHub App (installation tokens, no personal token) is the other way: see `GITHUB_APP_ID` above and [docs/07-github-app-todo.md](docs/07-github-app-todo.md). If you set up both, the app is used.

1. **Secret.** Generate one (`openssl rand -hex 32`) and set it as `WEBHOOK_SECRET` in `.env`. Never keep `change-me` on a reachable gateway. Replace the example `REDIS_PASSWORD` as well.
2. **Public URL.** GitHub cannot reach your machine's loopback address. Run a tunnel **on the same machine** in front of it, for example `ngrok http 127.0.0.1:8080` or `cloudflared tunnel --url http://127.0.0.1:8080` (only `cloudflared` was tried). A tunnel running in another container or machine cannot connect. This exposes the gateway to the internet: read [Known limitations](#known-limitations), run it only while testing, and never expose port 6379.
3. **Token.** Create a fine-grained personal access token limited to the test repository, with **Pull requests: Read and write** and **Contents: Read-only**. Set it as `GITHUB_TOKEN`. Pull requests: Read lets the worker list existing comments and read the current head commit, updating its comment needs the same Pull requests: Read and write as posting one (nothing more), and the token must be allowed to call `GET /user`, which a fine-grained personal access token can (no permission needed). The comments are attributed to the token's account, and that account's earlier comment is what the worker recognises and updates. With a GitHub App the same check works differently: the worker finds its own earlier comment by the marker **and** by its author, the app's bot account (`<slug>[bot]`, the slug from `GET /app`), so another bot's or a person's comment with the same marker is ignored.
4. **Claude or Gemini (optional).** Set `ANTHROPIC_API_KEY` for Claude (one job can make up to 6 billed requests if it keeps failing), or `REVIEW_PROVIDER=gemini` and `GEMINI_API_KEY` for Gemini (up to 16 requests per attempt and 48 per job for a large diff that keeps failing). **A free Gemini key may let Google use your prompts to improve its products and have people read them: use it only on public or throwaway repositories, and note that the dry run in step 6 already sends the diff to Google.** See [Reviewer providers](#reviewer-providers). Without a key, a live run posts a comment marked as a stub review.
5. **Webhook.** In the repository, open Settings, Webhooks, Add webhook:
   - Payload URL: `https://<your-tunnel-host>/webhooks/github`
   - Content type: **`application/json`** (GitHub's other option, form encoding, is rejected with 400)
   - Secret: the same value as `WEBHOOK_SECRET`
   - Events: "Let me select individual events", then only **Pull requests**
6. **Try a dry run first.** Keep `REVIEW_DRY_RUN=true` and run `docker compose up -d`. With a token set, the worker fetches the real diff and logs the comment instead of posting it. The logged comment can quote the code.
7. **Go live.** Set `REVIEW_DRY_RUN=false` and run `docker compose up -d`. Jobs still waiting in the queue are then posted too.

Opening, reopening or pushing to a pull request, or marking a draft ready, queues a review. Drafts are ignored. GitHub's initial `ping` is answered `ignored` whatever its content type, so a successful ping does not show that the content type is right. Check the webhook's "Recent Deliveries" for a pull request event answered 202.

`scripts/smoke.sh` refuses to run while a token or an Anthropic or Gemini key is set, or `REVIEW_PROVIDER` is `claude` or `gemini`.

## Dead letters

A job that fails 3 times (about two minutes, as retries wait for 60 seconds of idle time) is moved to the `reviews:dead` stream with two fields: `payload` (the job as queued) and `error`.

These commands need no password argument, as `redis-cli` in the Redis container already has it.

~~~bash
docker compose exec -T redis redis-cli XLEN reviews:dead                    # how many
docker compose exec -T redis redis-cli XREVRANGE reviews:dead + - COUNT 10  # newest first
docker compose exec -T redis redis-cli XPENDING reviews:jobs reviewers      # jobs not yet finished
docker compose logs worker | grep -E "job failed|job dead-lettered"
~~~

To try it without any external call, queue an invalid job, wait a little over two minutes, then list the dead letters:

~~~bash
docker compose exec -T redis redis-cli XADD reviews:jobs '*' payload '{"delivery_id":"demo-broken-job"}'
~~~

After fixing the cause, queue a job again by adding its `payload` to `reviews:jobs`, then delete the dead entry by its ID (the line above each entry's fields):

~~~bash
docker compose exec -T redis redis-cli XADD reviews:jobs '*' payload '<payload JSON>'
docker compose exec -T redis redis-cli XDEL reviews:dead <entry-id>
~~~

Windows PowerShell 5.1 strips the double quotes inside such an argument. There, write each one as `\"`, for example `'{\"delivery_id\":\"...\"}'`.

Redelivering the webhook from GitHub does not re-run a job that was queued in the last 24 hours: it keeps its delivery ID and is answered `duplicate`.

## Known limitations

These are known and not fixed. Details are in [docs/PROGRESS.md](docs/PROGRESS.md).

**Security and exposure**

- Compose publishes its five ports on 127.0.0.1 only. Any user or program on this machine can still connect to them; Redis then asks for the [password](#redis-password), which protects little while it is the example value. [Docker's documentation](https://docs.docker.com/engine/network/port-publishing/) warns that on Linux with Docker Engine older than 28.0, hosts on the same network segment can still reach ports published on localhost.
- The API accepts the shared bearer token or a GitHub login on an allowed list; there are no other user accounts, no roles, no TLS and no limit on wrong guesses: use a long random token and a long `SESSION_SECRET`. The API serves at most 16 connections at once, so a local program can keep others out. Records hold repository names and review text, which can quote code.
- Each container holds [only its own variables](#which-service-gets-which-variable), but in plain text: whoever can use Docker on the machine can read them. The internet-facing gateway holds the webhook secret and the Redis password, which gives full access to the queue.
- Do not expose ports 3000, 8081 or 5432 through a tunnel; only the gateway (8080) is meant to be reachable.
- Redis connections are not encrypted, there is one password with full access (no per-service users), and whoever can use Docker on the machine can [read it](#redis-password).
- The gateway accepts up to 25 MiB per request before it can check the signature, but the memory held by request bodies is capped at 128 MiB in total and a request over the cap is refused with 503 ([Gateway limits](#design-decisions)). Still open: there is **no per-IP rate limit**, **no limit on the number of connections** (each costs a few KiB, and slow ones are cut off after 10 seconds), headers are not counted in the budget, a signed request can briefly take about twice its size, and the container's memory can stay above the budget for a while after a burst. A legitimate webhook refused while large uploads fill the budget is lost, as GitHub does not redeliver. It serves plain HTTP.
- Diffs are untrusted input to the model (Claude or Gemini). The prompt and the comment formatting lower the risk of prompt injection but cannot remove it.
- **The free Gemini tier may use your diffs to improve Google's products and show them to human reviewers.** Use `REVIEW_PROVIDER=gemini` only on public or throwaway repositories. Dry run still sends the diff to Google ([Reviewer providers](#reviewer-providers)).

**Delivery and durability**

- Redis data is on a named volume with an append-only file flushed every second: it survives `docker compose down`/`up` and a killed Redis, but a failure of the machine can lose about the last second of writes, and `docker compose down -v` erases everything. Details, upgrade notes and how to wipe it: [Data and durability](#data-and-durability). There are no backups.
- GitHub does not automatically redeliver a failed delivery. A webhook refused with 503 (Redis unavailable, or the gateway busy with large uploads) is lost unless it is redelivered manually or through GitHub's API.
- **One comment per pull request, mostly.** Every comment starts with a hidden marker line (`<!-- reviewloop:v1 repo=... pr=... head=<sha> -->`). In a live run the worker, before the diff fetch and the review, lists the pull request's comments (all pages, up to 1000) and takes the newest one by the account that owns `GITHUB_TOKEN` (or, with a GitHub App, by the app's bot) that starts with this pull request's marker. No such comment: a new one is posted. Same head commit: the job is skipped. Another head: the comment is updated in place, unless the pull request has meanwhile moved past the job's commit, in which case the job is skipped and the newer one does the work. A comment deleted in the meantime (404) is replaced by a new one. Nobody else's comment is edited. It does **not** cover: (a) two workers on the same pull request at once (two jobs for two pushes, or one job claimed again after 60 seconds): nothing locks, so there can be two comments, or an older review written last; (b) comments left by earlier versions, one per push: only the newest is updated and the others stay as they are, and if the newest is deleted the next push updates the one before it; (c) a human editing the first line of the comment (it is then no longer recognised); (d) GitHub's lists lagging behind a fresh post; (e) a new token owner (another account's comments are not recognised); (f) a personal token for which `GET /user` is refused (403 or 404): the check is then off, with a warning, and every review is a new comment (a GitHub App does not use `GET /user`); (g) a push whose review fails all 3 attempts: the comment keeps the review of the earlier commit, and nothing on it says so. A failed lookup (network, 5xx, 403, rate limit, more than 1000 comments) fails the job, which is retried and finally dead-lettered; nothing is written blind.
- With more than one worker, a job that runs for over 60 seconds can be claimed again while still running, and so run twice or be dead-lettered early. Nothing refreshes its idle time.
- The streams are never trimmed, so the volume grows by roughly 0.4 KB per job for good.

**Records and dashboard**

- Records [can be lost](#data-and-durability), and there is no retention limit or backup.
- Queued and running jobs are not shown, and there is no refresh button or polling.
- Login with GitHub allows or refuses a person; there are no roles, editing or re-running of reviews, or links to GitHub. The login flow has never run against the real GitHub.
- The records do not say whether a run was a dry run, only whether the review was posted. A comment that was posted or updated but whose reply was lost is recorded as not posted. A review recorded as posted may since have been replaced on GitHub by a later one.

**Reviews**

- A job has 40 seconds to fetch the diff and get the review. **A large diff may need longer with Claude**, and then fails 3 times and is dead-lettered; with Gemini, the calls that did not finish are named in a partial comment. Real latency has hardly been measured. Writing the comment can take about 10 seconds more (one budget for an update, or for an update that finds the comment gone and the post that follows; longer if DNS or GitHub's response headers are very slow), and a slow Redis another 5 for the acknowledgement, so the bounded worst case is about 57.5 seconds, under the 60 second reclaim time.
- **Gemini reviews a larger diff in up to 8 separate calls.** A bug that needs two files to be seen can be missed, a finding repeated in different words appears twice, and the summary is the calls' summaries, each cut short. A large pull request can use up a free tier's per-minute request limit. A review with failed calls (a 429, a 503, a timeout) is retried, which uses more quota and delays the comment by about two minutes if it stays partial; a partial review is posted only on the last attempt. Review quality has been measured once since this change ([Demo](#demo)).
- Rate limits that outlast the 3 attempts (about two minutes) dead-letter the job. Each attempt reviews again, and a review that could not be posted is not kept.
- Diffs are cut to 200 KB by leaving out whole files; the comment names them (up to 30, then "and N more"; beyond 10 MiB of diff the rest is not read, and the comment says so). GitHub may refuse very large diffs altogether, and the job is then dead-lettered.
- The worker reviews the pull request's current diff, which may be newer than the commit that triggered the job. The comment's marker then names the older commit until that newer push's own job updates it.
- A renamed repository that answers with a redirect fails, as redirects are not followed.
- The result is one summary comment per pull request, updated on each push, with the review text in plain monospace code blocks, not inline comments. Earlier reviews are only in GitHub's edit history of the comment (and in the records). An edit sends no notification.

**Not verified**

- The dashboard in browsers other than Chrome, and findings or file lists on a running stack (only in component tests).
- Anything against the real Anthropic API. Gemini and GitHub have only had the short trial in [Demo](#demo): one repository, one model, one run per pull request.
- A native Linux Docker engine, latency under concurrent load, and Docker restarting a crashed worker.

## How this project is built

This repo follows the Anthropic AI Software Development Life Cycle. Every stage is written down and reviewed before the next one starts.

| Stage | Document |
|---|---|
| Intent | [docs/01-intent.md](docs/01-intent.md) |
| Spec | [docs/02-spec.md](docs/02-spec.md) |
| Tickets | [docs/03-tickets.md](docs/03-tickets.md) |
| Plans | [docs/04-plan-m1.md](docs/04-plan-m1.md), [docs/06-plan-m2.md](docs/06-plan-m2.md), [docs/08-plan-m3.md](docs/08-plan-m3.md) |
| Deploying | [docs/09-deploy.md](docs/09-deploy.md) |
| Build log | [docs/PROGRESS.md](docs/PROGRESS.md) |

## Kubernetes, Terraform and CI/CD (Milestone 3)

Nothing in this section has touched a real cloud account.

- `deploy/helm/reviewloop`: a Helm chart for all six services. Each gets only its own variables (the same lists as Compose), secrets come from one existing Kubernetes Secret, every container has requests, limits, probes and a locked-down security context, and NetworkPolicies allow only the gateway from outside and Redis and Postgres only from their clients. `REVIEW_DRY_RUN` is `"true"` unless you change it.
- `deploy/terraform`: namespace, Secret and Helm release for any cluster you point a kubeconfig at. No cloud provider, no credentials. See its README for what it creates and a rough cost.
- Checks that need no cluster: `bash scripts/check-chart.sh`, `bash scripts/check-terraform.sh`, `bash scripts/check-no-secrets.sh`, `bash scripts/check-workflows.sh`, `bash scripts/scan-images.sh` (Trivy). CI runs them all.
- `bash scripts/test-k8s.sh` deploys to a throwaway kind cluster with the stub reviewer and removes it again (needs `kind`).
- `.github/workflows/release.yml` builds, scans and pushes the images to `ghcr.io/<owner>` only when a `v*` tag is pushed, and needs no repository secret.
- What you must do by hand to deploy for real, step by step with costs: [docs/09-deploy.md](docs/09-deploy.md).

## Observability (optional, M4)

A plain `docker compose up` starts none of this. To add Prometheus, Grafana, an OpenTelemetry Collector and Tempo, set `GRAFANA_ADMIN_PASSWORD` in `.env` (your own value; empty or `change-me...` is refused) and run:

```
docker compose --profile observability up -d --build
```

Grafana is at http://127.0.0.1:3001 (user `admin`) with the "ReviewLoop" dashboard already loaded; Prometheus is at http://127.0.0.1:9090 with the alert rules of `observability/prometheus/alerts.yml`. The gateway (`:9100`) and worker (`:9101`) metrics ports are reachable inside the Compose network only. Every published port is on 127.0.0.1, nothing leaves your machine, and no label holds a repository, pull request, delivery id or token. `bash scripts/check-observability.sh` checks the configs, runs the rules' unit tests with `promtool` and needs only docker and python. Series and rules: [docs/02-spec.md](docs/02-spec.md); plan: [docs/10-plan-m4.md](docs/10-plan-m4.md).

### Traces

Tracing is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set (empty in `.env.example`: nothing is sent anywhere). With the profile running, set it to `http://otel-collector:4318` in `.env` and `docker compose --profile observability up -d`; a webhook then produces one trace across the gateway (`gateway.webhook`, `gateway.enqueue`) and the worker (`worker.job`, and `worker.external_call` for GitHub or Gemini calls), found in Grafana under Explore, data source Tempo. The W3C `traceparent` travels as a second field of the stream entry; an entry without one (older gateway, tracing off) is processed like any other. Spans hold only fixed names and `peer.service` (`github` or `gemini`), `reviewloop.outcome`: never a repository, pull request, delivery id, token or diff. The trace id is added to the job's log lines (`trace_id`) next to the delivery id. A collector that is down never fails or delays a webhook or a job: spans wait in a bounded queue and are dropped. Not wired into the Helm chart's network rules: in a cluster, `tracing.otlpEndpoint` sets the variable but you must also allow the egress yourself ([docs/09-deploy.md](docs/09-deploy.md)).

### Several workers and autoscaling

Any number of workers can share the queue: `docker compose up -d --scale worker=3` works (every job runs once, one comment per pull request, nothing stays pending: tested in `worker/tests/test_multi_worker.py` and with the load test). In a cluster, `autoscaling.enabled=true` in the Helm chart adds a KEDA `ScaledObject` that scales the worker between `minReplicas` (at least 1) and `maxReplicas` on the unread entries of the stream; it needs KEDA installed in the cluster and is off by default.

### Load test

`bash scripts/loadtest/run.sh smoke` (or `ramp`, `spike`, `soak`, `all`) sends signed made-up webhooks to the gateway on `127.0.0.1` only and checks that every one became exactly one review. See [scripts/loadtest/README.md](scripts/loadtest/README.md). It does not run in CI.

## Roadmap

| Milestone | Goal | State |
|---|---|---|
| M1 | Gateway, queue and one worker, end to end, locally in Docker Compose | Complete |
| M2 | PostgreSQL, read-only API and a React/TypeScript dashboard | Complete |
| M2 | GitHub App and GitHub login | Built (M2-GA-1, M2-GA-2); [registering the app is the owner's step](docs/07-github-app-todo.md) |
| M3 | Terraform, Kubernetes and a CI/CD pipeline | Built and checked offline and on a local kind cluster; [deploying for real is the owner's step](docs/09-deploy.md). Autoscaling on queue depth came in M4 |
| M4 | Observability (OpenTelemetry, Prometheus, Grafana), autoscaling on queue depth, load testing and the write-up | Built and checked on one laptop (metrics, traces, local Grafana stack, KEDA chart option, load test); not verified on a cluster or on GitHub. Write-up with the measurements: [docs/11-writeup.md](docs/11-writeup.md); plan: [docs/10-plan-m4.md](docs/10-plan-m4.md) |

## Author

Aly Mahmoud: [github.com/AlyMohamedd](https://github.com/AlyMohamedd)
