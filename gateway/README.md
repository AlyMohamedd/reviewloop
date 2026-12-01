# gateway

Go service that receives GitHub pull-request webhooks, verifies the signature, filters events, dedupes by delivery ID and enqueues jobs to Redis Streams.

Built in tickets M1-02 to M1-05. See docs/02-spec.md and docs/04-plan-m1.md.

## Run and test

The gateway listens on port 8080 and reads `REDIS_URL` from the environment.

- `GET /healthz`: 200 while the process is up.
- `GET /readyz`: 200 if Redis answers a PING, otherwise 503.
- `POST /webhooks/github`: 501 until M1-03 to M1-05.

Tests need a running Docker daemon (testcontainers-go starts Redis): `go test ./...`
