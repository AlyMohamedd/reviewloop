# 01 Intent

Stage 1 of the AI SDLC: what problem this solves, for whom, and what done looks like.

## Problem

Pull requests wait for human review, and small mistakes (missing error handling, unsafe input handling, unclear naming, missing tests) slow reviewers down. A first automated pass can catch the obvious issues before a person looks.

## Users

- **Pull-request authors**, who want quick feedback before asking a teammate.
- **Reviewers**, who want the obvious issues already flagged so they can focus on design.

## Goals

1. Receive GitHub pull-request events reliably and never lose or double-process one.
2. Review each pull-request diff with Claude and return structured findings.
3. Post the review back to the pull request.
4. Show cloud and distributed-systems engineering practice: queues, retries, idempotency, containers, infrastructure as code, CI/CD, observability.

## Non-goals

- Replacing human review. The service only leaves comments.
- Auto-merging, auto-fixing or pushing code.
- Supporting platforms other than GitHub.
- Multi-tenant billing.

## Success criteria for the whole project

- A real pull request on a test repo gets a review comment within 60 seconds of opening.
- The same webhook delivered twice produces exactly one review.
- A crashed worker never loses a job.
- The system is deployed to the cloud from a pipeline, with dashboards showing latency and queue depth.

## Success criteria for Milestone 1

- The full path works locally with Docker Compose: signed webhook in, review comment out (or a dry-run log line).
- Invalid signatures are rejected and duplicates are ignored, both covered by automated tests.
- Failed jobs retry a bounded number of times and then land in a dead-letter stream.

## Constraints

- Java 21 with Spring Boot for the gateway. Python 3.12 for the worker.
- Redis Streams as the queue in Milestone 1.
- No secrets in the repo. All configuration comes from environment variables.
- The Anthropic API key is optional in tests: a stub reviewer is used when no key is set.

## Open questions

- Should reviews be one summary comment or inline line comments? Milestone 1 posts one summary comment. Inline comments are revisited in Milestone 2.
- Kafka instead of Redis Streams? Revisit in Milestone 3 when moving to Kubernetes.
