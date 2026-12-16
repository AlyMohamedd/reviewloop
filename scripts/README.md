# scripts

## smoke.sh: end-to-end smoke test

Sends a signed webhook to the running stack, sends it again under the same delivery ID (expecting `duplicate`), and waits for the worker to log exactly one dry-run review. It gives up after 30 seconds. Run it in Git Bash on Windows, or bash on Linux, from a fresh clone:

```bash
cp .env.example .env
docker compose up -d --build
bash scripts/smoke.sh
```

It needs Docker with Compose 2.24 or newer, curl, and openssl or Python 3.

The stack's configuration (`.env`, or your shell, which [wins over it](../README.md#which-service-gets-which-variable)) must have:

| Variable | Value |
|---|---|
| `WEBHOOK_SECRET` | not empty (the example's placeholder is enough locally) |
| `REDIS_URL` | the compose Redis, as in the example |
| `REDIS_PASSWORD` | not empty ([Redis password](../README.md#redis-password)); the script itself never reads it |
| `REVIEW_DRY_RUN` | `true`, or unset |
| `GITHUB_TOKEN` | empty |
| `ANTHROPIC_API_KEY` | empty |
| `GEMINI_API_KEY` | empty |
| `REVIEW_PROVIDER` | unset, or `stub` |

The fixture's repository is made up, so the script refuses to run against a worker that is in live mode or has a token, an Anthropic or Gemini key, or `REVIEW_PROVIDER=claude` or `gemini`. After changing `.env`, run `docker compose up -d`.

The webhook is signed with `WEBHOOK_SECRET` from your shell if it is set there, otherwise with the running gateway's value. The secret is not printed. It is briefly visible, hex encoded, in the local process list while openssl runs.

## fixtures

`fixtures/pull_request.opened.json` is a copy of `gateway/testdata/pull_request.opened.json`. It is hand-built to resemble a GitHub `pull_request` delivery and holds only fictitious data.

## Other scripts

- `test-smoke.sh`: tests `smoke.sh` against a real compose stack in its own project. Stop any running stack first.
- `test-durability.sh`: ticket H-02. In a new, uniquely named compose project it queues jobs with the worker stopped, runs `down` and `up`, and checks that the jobs, a dead letter and the dedupe keys survived and that each job is processed once (one job was taken but never acknowledged, so it is redelivered after 60 seconds); then it does the same around `docker compose kill redis`. It refuses a live or tokened worker. Its cleanup runs `docker compose down -v --rmi local` for that project only. Stop your stack first. It takes about two and a half minutes.
- `test-scaffold.sh`: checks that the compose stack starts, publishes its ports on 127.0.0.1 only and requires the Redis and Postgres passwords. It ends with `docker compose down`.
- `run-overnight.ps1`: the unattended build runner described in [docs/05-overnight-run.md](../docs/05-overnight-run.md).
