# 06 Plan: Milestone 2 (records, API and dashboard)

Scope: PostgreSQL in Compose, a record of every job and review, a read-only REST API, and a small React/TypeScript dashboard. **No GitHub App and no OAuth**: that needs the owner, see [07-github-app-todo.md](07-github-app-todo.md).

## Invariants kept from Milestone 1

`REVIEW_DRY_RUN` defaults to true; a job ends inside the 60 s reclaim time; one review comment per head commit; nothing is published beyond 127.0.0.1; the smoke test passes with the stub.

## Design

| Piece | Choice |
|---|---|
| Database | `postgres:17-alpine`, service `postgres`, port 127.0.0.1:5432, named volume `postgres-data`, password `POSTGRES_PASSWORD` (required by Compose, like `REDIS_PASSWORD`) |
| Migrations | Numbered SQL files in `worker/migrations`, applied once each, under an advisory lock, by the worker and the API at startup |
| Writing records | The worker writes **after** it has acknowledged, failed or dead-lettered the job, never before the comment is posted. A database error is logged and never fails or repeats a job. So a crash in that gap loses a record, and no job time is spent on the database before the acknowledgement |
| What is stored | Job: delivery ID, repository, PR number, commit, action, status, attempts, times, duration, error. Review: reviewer, model, summary, findings, failed files, dropped files, whether it was posted |
| No secrets | The diff is never stored. Token-like strings in summaries, findings and errors are replaced before writing (a safeguard, not a guarantee) |
| API | Python standard library HTTP server, service `api` (the worker image, another command), port 127.0.0.1:8081. GET only. `Authorization: Bearer $DASHBOARD_TOKEN`, compared in constant time; with no token set every request is refused |
| Endpoints | `GET /api/reviews?limit=&before=`, `GET /api/reviews/{id}`, `GET /api/stats`, `GET /healthz` (no token) |
| Dashboard | React and TypeScript built with Vite, served by unprivileged nginx on 127.0.0.1:3000, which forwards `/api` to the API. The token is typed in and kept in `sessionStorage`. All review text is rendered as text, never as HTML |

The API's JSON shapes, limits and errors are in [worker/README.md](../worker/README.md#api). A review's id there is its job's id, so that jobs without a review are listed too. The public placeholder `DASHBOARD_TOKEN` of `.env.example` (anything starting `change-me`) counts as no token.

Not included: GitHub login, multiple users, editing or re-running reviews, retention or backups.
