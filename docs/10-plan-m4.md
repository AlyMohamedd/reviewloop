# 10 Plan: Milestone 4 (observability, autoscaling, load testing, write-up)

Status: **built** on branch `m4-plan`; the record of what was done, measured and left out is in [PROGRESS.md](PROGRESS.md) and [11-writeup.md](11-writeup.md). The tickets are M4-01 to M4-10 in [03-tickets.md](03-tickets.md).

Scope, taken from the README roadmap and the "Not in this milestone" list of [08-plan-m3.md](08-plan-m3.md): metrics and traces (Prometheus, OpenTelemetry, Grafana), autoscaling the worker on queue depth, load testing, and a write-up of what was built and measured. It also holds one small leftover: the Redis version is `7-alpine` in the chart, CI and tests but `8-alpine` in Compose (M4-01).

Like M3, everything is built and checked **on this laptop and offline from any cloud account**. No real GitHub, Gemini or Claude call is made by any test or load test; the stub reviewer and `REVIEW_DRY_RUN=true` are used throughout.

## Invariants kept

`REVIEW_DRY_RUN` defaults to `true`; one comment per pull request (G-05), also with several workers at once; a job ends inside the 60 s reclaim time; each service gets only its own variables (G-04); Compose publishes on 127.0.0.1 only; no secret in any committed file; no secret, token, diff or repository content in a metric label, a span attribute or a log line. Observability must never make a request fail: if the metrics or tracing backend is down or not configured, the gateway and worker behave exactly as before.

## Design

| Topic | Choice |
|---|---|
| Metrics | Prometheus text format. Gateway and worker each serve `/metrics` on a **separate port** (gateway 9100, worker 9101), never on the public port and never behind the Ingress. The Go gateway uses `prometheus/client_golang`, the worker `prometheus_client` (both new dependencies, pinned, scanned by Trivy and kept current by Dependabot) |
| What is measured | Gateway: webhooks by outcome (accepted, duplicate, ignored, bad signature, too large, busy), request duration, enqueue duration. Worker: jobs by result (done, retried, failed, dead-lettered), review duration, GitHub and Gemini call duration and errors, claim and reclaim counts. Queue: stream length, pending entries and age of the oldest pending entry. Labels are fixed small sets only (no repository, pull request, user or delivery id: cardinality and privacy). `delivery_id` goes in traces and logs, not in metrics |
| Queue depth | Read by the worker from Redis (`XLEN`, `XPENDING`) at scrape time, with a short cache, so the number exists without a separate exporter and the same Redis commands feed the autoscaler |
| Tracing | OpenTelemetry. One trace per delivery: the gateway span, the Redis hand-off (the W3C `traceparent` travels in a field of the stream entry) and the worker spans for fetch, review and post. Export is OTLP and **off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set**; unset means a no-op tracer. Sampling is configurable, 100% in the local stack. Tests use an in-memory exporter |
| Local stack | A Compose profile `observability` (not started by default, so `docker compose up` and the smoke test are unchanged): Prometheus, Grafana, an OpenTelemetry Collector and Tempo. All images pinned by tag, all ports on 127.0.0.1, Grafana provisioned from files (data sources, one dashboard, alert rules) and its admin password from `.env` with the same "change-me is refused" rule as the other secrets |
| Dashboards and alerts | One Grafana dashboard as JSON (rate, errors, latency, queue depth and age, worker count) and Prometheus alert rules (queue age over 5 minutes, dead-lettered jobs, gateway 5xx rate, worker not scraping). Rules are checked with `promtool`, the dashboard JSON with a test that every query uses a metric that exists |
| Chart | Metrics ports on the Services (ClusterIP), optional `ServiceMonitor` objects (`metrics.serviceMonitor.enabled`, default false, because the CRD is not in a bare cluster), a NetworkPolicy rule that lets only the namespace named in `metrics.scrapeNamespace` reach the metrics ports, and OTLP settings by environment variable. The monitoring stack itself (kube-prometheus-stack or a managed one) is the owner's, documented, not built |
| Autoscaling | The worker scales on queue depth with **KEDA** (`ScaledObject`, Redis Streams scaler: pending plus unread entries per replica), off by default (`autoscaling.enabled=false`), minimum 1, maximum from values. Why KEDA and not a plain HPA: the HPA needs a metrics adapter for an external metric, KEDA reads Redis directly and can authenticate with the existing Secret. Scale-down must not cut a job: the worker already stops after the current job on SIGTERM, and `terminationGracePeriodSeconds` is set above the longest job. Scale to zero is not used |
| Correctness with many workers | A test starts N workers on one consumer group against the stub reviewer and checks: every job done once, one comment per pull request, no entry left pending. This is the same test locally (`docker compose up --scale worker=3`) and on kind |
| Load test | k6 from a pinned `grafana/k6` image against the local Compose stack on loopback, signed webhooks (HMAC computed in the script from a test secret), stub reviewer, dry run. Scenarios: ramp, spike, a short soak. Thresholds: p95 gateway latency, zero lost jobs, zero duplicate comments, queue drains. Results are written under `logs/` (ignored by git) and the numbers that go into the write-up are copied into the document with the machine they were measured on. It never targets anything but `127.0.0.1` (the script refuses another host) |
| CI | `promtool check rules` and `check config`, dashboard test, the new unit tests, `composecheck` for the new profile (loopback only, pinned tags, per-service variables), `check-chart.sh` with the new values, Trivy on the new third-party images. The load test is **not** in CI (too slow and machine-dependent); CI runs only its script check (`k6 inspect`) |
| Write-up | `docs/11-writeup.md`: problem, architecture, the decisions and what was rejected, the invariants and how each is tested, load test results and what they do and do not show, what is not verified (everything that needs a real cluster, cloud or GitHub App) |

## Tickets

See [03-tickets.md](03-tickets.md), M4-01 to M4-10. Order: M4-01 Redis versions match, M4-02 gateway metrics, M4-03 worker and queue metrics, M4-04 tracing, M4-05 local stack, M4-06 chart integration, M4-07 autoscaling, M4-08 load test, M4-09 CI, M4-10 write-up and roadmap. M4-02 and M4-03 come before the stack so the stack has something to show; M4-07 needs M4-03 (queue depth) and M4-06 (chart).

## Decisions the tickets rest on (change here first if you disagree)

1. Official client libraries for Prometheus and OpenTelemetry, not hand-written exposition text. The cost is two new dependencies per language; the gain is that the format is right by construction.
2. Tempo for traces and no log aggregation (Loki is not in this milestone): logs stay JSON on stdout with `delivery_id`, and the trace id is added to them so a log line can be found from a trace.
3. KEDA for the autoscaler, optional, with the manifests checked offline (kubeconform with the KEDA CRD schema from the datree catalog, or skipped with a stated reason) and applied on kind only if KEDA installs without admin rights and without a cloud account.
4. The load test runs only locally. A number measured on a laptop is reported as that, not as a capacity claim for a cluster.

## Not in this milestone

A real monitoring stack in a real cluster, alert delivery (Alertmanager receivers, paging), log aggregation, long-term metric storage, a managed-database module, TLS and DNS (the owner's, see [09-deploy.md](09-deploy.md)), autoscaling the gateway (it holds no queue; scale it by hand with replicas), load tests against anything but loopback.

**Change made while building M4-04:** this plan and ticket M4-04 first had `delivery_id` as a span attribute. The rule for the M4 run is that no delivery id, repository name, token or diff content goes into any metric label, span attribute or new log line, so spans hold fixed names only and the trace id in the log lines (next to the existing `delivery_id`) is the link between a log line and a trace.
