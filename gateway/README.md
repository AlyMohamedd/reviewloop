# gateway

Go service that receives GitHub pull-request webhooks, verifies the signature, filters events, dedupes by delivery ID and enqueues jobs to Redis Streams.

Built in tickets M1-02 to M1-05. See docs/02-spec.md and docs/04-plan-m1.md.

## Run and test

The gateway listens on port 8080 and reads `REDIS_URL` and `WEBHOOK_SECRET` from the environment. If `WEBHOOK_SECRET` is empty it logs a warning and rejects every webhook.

- `GET /healthz`: 200 while the process is up.
- `GET /readyz`: 200 if Redis answers a PING, otherwise 503.
- `POST /webhooks/github`: 401 unless `X-Hub-Signature-256` matches the raw body; 413 if the body is over 25 MiB. Correctly signed requests get 501 until M1-04 and M1-05.

Tests need a running Docker daemon (testcontainers-go starts Redis): `go test ./...`
