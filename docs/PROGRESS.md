# Progress log

Running log of what each Milestone 1 ticket did, decisions made, and anything left over. One entry per merged ticket, oldest first.

## M1-01: Repo scaffold and Docker Compose skeleton

- Added `gateway/` and `worker/` folders, each with a short README and a placeholder Alpine Dockerfile (`sleep infinity`) that will be replaced by the real multi-stage builds in M1-02 and M1-06.
- Added `docker-compose.yml` with three services: `redis` (redis:7-alpine, `redis-cli ping` health check), `gateway` and `worker` (both build from their folder, depend on redis being healthy, read optional `.env` via `env_file.required: false`).
- Added `.env.example` listing every variable from docs/02-spec.md (`WEBHOOK_SECRET`, `REDIS_URL`, `GITHUB_TOKEN`, `ANTHROPIC_API_KEY`, `REVIEW_DRY_RUN`), no real secrets. `.gitignore` already excludes `.env`.
- Test written first: `scripts/test-scaffold.sh` checks the required scaffold files exist, validates `docker compose config`, runs `docker compose up -d --build`, polls each of the three services until it reports `running` (and `healthy` where a health check is defined) within 60 seconds, then tears down. This is the ticket's "done when" check, automated.
- Decision: `docker-compose.yml` requires Docker Compose 2.24+ for the `env_file: required: false` key; noted in a comment at the top of the file since the spec/plan didn't pin a Compose version.
- Verified manually: `bash scripts/test-scaffold.sh` passes — redis reports `running (healthy)`, gateway and worker report `running`, then `docker compose down` leaves no containers behind.
- Nothing left open for this ticket. Gateway and worker Dockerfiles are intentionally placeholders; M1-02 and M1-06 replace them with real builds.
