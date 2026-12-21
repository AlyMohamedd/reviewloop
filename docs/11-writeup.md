# 11 Write-up: observability, autoscaling and a load test for ReviewLoop

Milestone 4 added eyes and a stress test to a working system. Everything here was built and checked on one laptop, with no cloud account, no real GitHub, Gemini or Claude call, and `REVIEW_DRY_RUN=true`. Where this document gives a number it says where it came from. Numbers that were not measured are not here.

## Problem

ReviewLoop receives GitHub pull-request webhooks and turns each into a review comment. After M3 it ran in Docker Compose and on Kubernetes, but there was no way to see it work: no count of jobs, no queue depth or age, no way to follow one delivery across the gateway, Redis and the worker, and no evidence of how it behaves when many webhooks arrive at once, or whether adding workers is safe.

## What was added

| Part | What it is | Where |
|---|---|---|
| Metrics | Prometheus metrics on a separate port of each program (gateway 9100, worker 9101), never on the public port. Fixed label sets only. Queue depth, backlog and the age of the oldest pending job are read from Redis at scrape time, cached 5 s | `gateway/metrics.go`, `worker/metrics.py`, spec section "Worker and queue metrics" |
| Traces | OpenTelemetry, off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set. W3C `traceparent` travels as a second field of the Redis stream entry. Four span names, no request data | `gateway/tracing.go`, `worker/tracing.py` |
| Local stack | Compose profile `observability`: Prometheus, OpenTelemetry Collector, Tempo, Grafana (dashboard of 13 panels, 5 alert rules with unit tests). All published ports on 127.0.0.1 | `docker-compose.yml`, `observability/` |
| Chart | Metrics ports and Service, a NetworkPolicy rule for the scrape namespace only, optional `ServiceMonitor`, optional KEDA `ScaledObject` | `deploy/helm/reviewloop/` |
| Several workers | A test and a live run with three workers on one consumer group | `worker/tests/test_multi_worker.py` |
| Load test | k6 from a pinned image, signed webhooks, loopback only, verdict from the system's own counters and logs | `scripts/loadtest/` |
| CI | New job for the observability configs and the load test tooling, a scan of the third-party images | `.github/workflows/ci.yml`, `scripts/scan-third-party.sh` |

## Decisions, and what was rejected

- **Queue depth read by the worker, not a Redis exporter.** One fewer container, and the same three Redis commands (`XLEN`, `XINFO GROUPS`, `XPENDING`) feed the dashboard and the autoscaler. Rejected: `redis_exporter`, which cannot report the age of the oldest pending entry without extra work.
- **Metrics on their own port.** The gateway faces the internet; its public port serves three routes and `/metrics` is not one (checked: 404 on 8080). Rejected: `/metrics` on the webhook port behind a path rule, which one Ingress mistake would publish.
- **No labels that grow.** Labels are outcomes, routes and services from small fixed lists, created at start so a series exists before its first event. No repository, pull request, delivery id or token in any label, span attribute or new log line. Tests dump the exposition and every span and search for the forbidden strings.
- **Trace id in the logs instead of the delivery id in spans.** The plan had `delivery_id` as a span attribute; the rule for this milestone is that no delivery id goes into a span, so a log line and a trace are linked by `trace_id`. The existing log lines still carry `delivery_id`.
- **Metrics and tracing must not hurt the job.** Every metric update is wrapped so a metrics bug cannot fail a request or job; spans go to a bounded queue (512) with a 2 s export timeout and no retry, and are dropped when the collector is down. Tests point the exporter at a closed port.
- **KEDA for autoscaling, off by default.** A plain HPA needs an adapter for an external metric; KEDA reads Redis directly and can take the password from the existing Secret by reference. Scales on unread entries (a worker holds one job at a time, so pending entries say little about demand). Never to zero. Rejected: autoscaling the gateway (it holds no queue).
- **Tempo for traces, no Loki.** Logs stay JSON on stdout. Log aggregation is not in this milestone.
- **k6 for the load test, run from a pinned image.** Nothing installed on the host. Rejected: running a load generator against anything but loopback; the runner refuses any other target (25 spellings are tested, including `localhost`, `127.0.0.1@evil.example` and decimal forms).
- **Third-party image scan fails on CRITICAL, reports HIGH.** The newest Prometheus, Tempo and k6 images still carried HIGH findings with a fix in their Go dependencies when this was written (see PROGRESS, M4-09); only the vendor can update those. The existing scan of the project's own images still fails on HIGH.

## Invariants and how each is tested

| Invariant | Test |
|---|---|
| `REVIEW_DRY_RUN` defaults to true; no real external call | Every test and the load test use the stub reviewer; the load test refuses to start if a worker is live or holds a credential |
| Each service gets only its own variables | `composecheck` (Compose) and `chartcheck` (rendered chart) against one list; `OTEL_EXPORTER_OTLP_ENDPOINT` added to the gateway and worker lists with the code that reads it |
| Metrics ports are not public | Compose does not publish 9100/9101 (checked live: not reachable from the host); the NetworkPolicy model allows only the scrape namespace to reach them and refuses every other pair; the chart's metrics port numbers must equal what the programs listen on |
| One comment per pull request, also with several workers | `worker/tests/test_multi_worker.py`: three consumers on one group, 60 jobs, each once, nothing pending; live with `--scale worker=3` |
| A job in flight finishes on scale-down | A test stops one worker mid-run; a chart rule requires `terminationGracePeriodSeconds` above the 40 s job deadline |
| No scale to zero, KEDA reads the worker's real stream and group | `chartcheck` autoscaling rules, 15 bad cases; the chart refuses to render `minReplicas=0` |
| Exporter down never delays or fails | Go and Python tests against a closed port |
| An entry without a traceparent still works | Parametrised test: none, empty, garbage, 5000 bytes |
| The load test cannot hit another host | 25 target spellings refused by the runner; the k6 script refuses on its own (`k6 inspect` fails for non-local targets) |
| The load test's verdict is not just k6's | `check_run.py` counts accepted webhooks, finished jobs and logged reviews per delivery, dead letters and queue depth; ten fake-data cases test it |

## Load test results

Machine: a Windows 11 laptop (Intel Core i7-9750H, 12 logical processors, 15.9 GB RAM), Docker Desktop, everything on this one machine, so the load generator competes with the system under test. Settings: one worker (three where stated), stub reviewer, dry run, `scripts/loadtest/run.sh`. These are single runs. They are measurements of this laptop, not capacity figures, and say nothing about a cluster or a real model provider.

| Run | Requests | Accepted (202) | Jobs finished | Reviewed once | Dead | Queue at end | Latency (ms) |
|---|---|---|---|---|---|---|---|
| `ramp` (5 to 100 requests/s over 40 s), 1 worker | 3049 | 3049 | 3049 | 3049 | 0 | empty | p95 28, p99 48, max 80 |
| `all` (ramp, then spike at 300/s for 10 s, then 20/s for 60 s), 1 worker | 7250 | 7250 | 7250 | 7250 | 0 | empty | p95 53, p99 111, max 511 |
| `ramp`, 3 workers, observability stack up, tracing off | 3049 | 3049 | 3049 | 3049 | 0 | empty | p95 44, p99 135, max 365 |
| `ramp`, 3 workers, observability stack up, tracing on (second and third runs after a restart) | 3049 and 3047 | all | all | all | 0 | empty | p95 154 and 95, p99 405 and 299 |
| `ramp`, 3 workers, tracing on, first run after the stack started | 2774 | 2774 | 2774 | 2774 | 0 | empty | p95 1031: failed the 500 ms gate |

How to reproduce: `docker compose up -d --build`, then `bash scripts/loadtest/run.sh ramp` (or `all`); the verdict is written to `logs/loadtest-<run>.json`. The rows come from the runs recorded in `docs/PROGRESS.md` (M4-08, M4-04, M4-07).

What this shows: nothing was lost and nothing was reviewed twice at up to 300 requests per second for 10 seconds, with one worker and with three; the gateway's answer stays fast because it only enqueues; tracing costs latency under load on this machine; a cold start of the whole stack is a bad time to measure.

What it does not show: how the worker behaves with a real model (the stub returns at once, so job time is not representative), behaviour on a cluster, behaviour over hours, or any price. No cost figure is given because none was measured.

## What was not verified

- Anything on a real cluster or cloud: scraping by a real Prometheus Operator, KEDA scaling up and down under a queue (the objects are validated offline against their CRD schemas and by the chart rules only), tracing through a real collector in a cluster (the chart does not open that egress).
- The GitHub workflows on GitHub itself. Every command in the new CI job was run locally from the same pinned images, and the workflow rules were checked by `scripts/check-workflows.sh`, but a run on a clean GitHub runner has not happened.
- The third-party images' HIGH findings: counted, not fixed (see above).
- Repeat runs of the load test for a spread; each row is one run.
- Real Gemini and Claude calls under load.
