# ReviewLoop: instructions for Claude Code

AI pull-request review service. Read README.md and docs/01-intent.md to docs/04-plan-m1.md before doing anything. The docs are the source of truth. This project follows the AI SDLC: Intent, Spec, Tickets, Plans.

## Working mode (important)

- You may be running unattended overnight. Nobody can answer questions. Decide, keep going, and record decisions in docs/PROGRESS.md.
- Work on exactly one ticket at a time, in the order in docs/03-tickets.md.
- If you are blocked by something you cannot fix (a missing tool, no network), write a "BLOCKED" entry in docs/PROGRESS.md saying what is missing and stop. Do not loop or retry the same failing step more than twice.
- Never change the spec to make a test pass. If the spec is wrong or ambiguous, choose the most reasonable reading, note it in docs/PROGRESS.md, and continue.

## Git workflow per ticket

1. git checkout main, then git pull origin main.
2. Create branch <ticket-id-lowercase>-<short-slug>, for example m1-02-gateway-skeleton.
3. Write tests first, then the code. Run the tests until they pass.
4. Run the ticket's "Done when" check from docs/03-tickets.md.
5. Commit with a message that starts with the ticket ID, for example "M1-02: gateway skeleton". Small, focused commits are fine, but the squash commit message must start with the ticket ID.
6. Push the branch, open a pull request with gh (title starts with the ticket ID, body lists the acceptance criteria covered), and squash-merge it once tests pass: gh pr merge --squash --delete-branch.
7. Confirm the squash commit is on origin/main.
8. Add a short entry to docs/PROGRESS.md in the same pull request: ticket ID, what was done, decisions, anything left.

Never push directly to main. Never force-push. Never commit .env or any secret.

## Stack and conventions

- gateway/: Go 1.23+, module github.com/AlyMohamedd/reviewloop/gateway, net/http standard library, go-redis v9. Tests with go test, table-driven where it fits. Redis integration tests use testcontainers-go. Fixtures in gateway/testdata.
- worker/: Python 3.12 in a virtual environment (worker/.venv, not committed). Dependencies in worker/requirements.txt: redis, requests, anthropic, jsonschema, pytest. Tests with pytest. Mock HTTP and the Anthropic client in tests.
- Docker Compose runs redis, gateway and worker. Dockerfiles are multi-stage where useful and run as a non-root user.
- Config only from environment variables listed in .env.example. REVIEW_DRY_RUN defaults to "true". If ANTHROPIC_API_KEY is empty, use the stub reviewer. Tests must never call the real Anthropic or GitHub APIs.
- Structured JSON logs; every job log line carries delivery_id.
- For HMAC signing in scripts, use openssl if available, otherwise python.
- Windows machine: commands run in Git Bash, so use forward slashes and POSIX commands.
- Keep it simple. Do not add features beyond the ticket.

## Definition of done for a ticket

Tests pass, the "Done when" check passes, the pull request is merged to main, and docs/PROGRESS.md has the entry.
