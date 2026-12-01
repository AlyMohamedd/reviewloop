# gateway

Go service that receives GitHub pull-request webhooks, verifies the signature, filters events, dedupes by delivery ID and enqueues jobs to Redis Streams.

Built in tickets M1-02 to M1-05. See docs/02-spec.md and docs/04-plan-m1.md.
