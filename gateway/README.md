# gateway

Go service that receives GitHub pull-request webhooks, verifies the signature, filters events, dedupes by delivery ID and enqueues jobs to Redis Streams.

Built in tickets M1-02 to M1-05. See docs/02-spec.md and docs/04-plan-m1.md.

## Run and test

The gateway listens on port 8080 and reads `REDIS_URL` and `WEBHOOK_SECRET` from the environment. If `WEBHOOK_SECRET` is empty it logs a warning and rejects every webhook.

- `GET /healthz`: 200 while the process is up.
- `GET /readyz`: 200 if Redis answers a PING, otherwise 503.
- `POST /webhooks/github`: 401 unless `X-Hub-Signature-256` matches the raw body; 413 if the body is over 25 MiB. Correctly signed requests then get 200 `ignored` for other events, other actions and drafts, 400 for a malformed payload or a missing required field (including `X-GitHub-Delivery`), and 501 for a reviewable pull request until M1-05 adds enqueueing. The GitHub webhook content type must be `application/json`.

Tests need a running Docker daemon (testcontainers-go starts Redis): `go test ./...`
