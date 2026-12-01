# ReviewLoop

[![CI](https://github.com/AlyMohamedd/reviewloop/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/AlyMohamedd/reviewloop/actions/workflows/ci.yml)

A cloud-native AI pull-request review service. A GitHub App receives pull-request webhooks, queues the work, has Claude review each diff, and posts the review back to the pull request.

**Status:** Milestone 1 is specified and ticketed. Nothing is built yet.

## How this project is built

This repo follows the Anthropic AI Software Development Life Cycle. Every stage is written down and reviewed before the next one starts.

| Stage | Document |
|---|---|
| Intent | [docs/01-intent.md](docs/01-intent.md) |
| Spec | [docs/02-spec.md](docs/02-spec.md) |
| Tickets | [docs/03-tickets.md](docs/03-tickets.md) |
| Plans | [docs/04-plan-m1.md](docs/04-plan-m1.md) |

## Milestone 1 architecture

~~~
GitHub --webhook--> Gateway (Go)
                      | verify HMAC signature, filter events, dedupe by delivery ID
                      v
                Redis Streams (reviews:jobs)
                      |
                      v
              Worker (Python) -- fetch diff --> GitHub API
                      |
                      +-- review diff --> Claude (Anthropic API)
                      |
                      +-- post review comment --> GitHub API
~~~

Everything runs locally with Docker Compose in Milestone 1.

## Roadmap

| Milestone | Goal |
|---|---|
| M1 | Gateway, queue and one worker, end to end, locally in Docker Compose |
| M2 | PostgreSQL, user login and a React/TypeScript dashboard |
| M3 | Terraform, Kubernetes with queue-based autoscaling, and a CI/CD pipeline |
| M4 | Observability (OpenTelemetry, Prometheus, Grafana), load testing and the write-up |

## Author

Aly Mahmoud: [github.com/AlyMohamedd](https://github.com/AlyMohamedd)
