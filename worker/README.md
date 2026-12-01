# worker

Python service that consumes review jobs from Redis Streams, fetches the pull-request diff, reviews it with Claude (or the stub reviewer) and posts or logs the result.

Built in tickets M1-06 to M1-09. See docs/02-spec.md and docs/04-plan-m1.md.
