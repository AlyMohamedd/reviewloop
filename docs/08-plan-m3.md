# 08 Plan: Milestone 3 (Kubernetes, Terraform, CI/CD)

Scope: everything needed to deploy ReviewLoop to Kubernetes, described as code and checked **offline or on this laptop**. Nothing here creates, changes or destroys a real cloud resource, and nothing uses a cloud account or credential. Deploying for real is the owner's job: [09-deploy.md](09-deploy.md).

## Invariants kept

`REVIEW_DRY_RUN` defaults to `true` (chart value `reviewDryRun: "true"`); one comment per pull request (G-05); a job ends inside the 60 s reclaim time (nothing here touches timing); Compose keeps publishing on 127.0.0.1 only; each service gets only its own variables (G-04), in Kubernetes too; no secret in any committed file.

## Design

| Topic | Choice |
|---|---|
| Packaging | One Helm chart, `deploy/helm/reviewloop`. Fixed short object names (`gateway`, `worker`, `api`, `dashboard`, `redis`, `postgres`), one release per namespace, so the dashboard's proxy target `api:8081` is the same as in Compose |
| Secrets | The chart never contains a secret value. Secrets are read from Kubernetes Secrets that **already exist** (`secrets.existingSecret`, default name `reviewloop-secrets`, created by hand or by Terraform from sensitive variables). Each container gets its keys one by one with `secretKeyRef`, never `envFrom` and never the whole Secret. The GitHub App key is a file from a Secret volume, worker only |
| Per-service variables | The same lists as `gateway/internal/composecheck`. A test renders the chart and compares them with the Compose lists |
| Stateful parts | Redis and Postgres as one-replica StatefulSets with a PVC each. For production the owner may use a managed Redis and Postgres instead (`redis.external`, `postgres.external`); this is documented, not built |
| Probes and resources | Readiness and liveness probes on every workload; requests and limits on every container; non-root, read-only root file system where the image allows, no privilege escalation, all capabilities dropped |
| Network | A default-deny NetworkPolicy per namespace, then allow rules: ingress controller to the gateway only; gateway to Redis; worker to Redis, Postgres and (egress) the internet on 443; api to Postgres; dashboard to api. Postgres only from worker and api, Redis only from gateway and worker. The dashboard and api have no Ingress (reach them with `kubectl port-forward`) |
| Terraform | `deploy/terraform`: generic, provider-agnostic. It uses the `kubernetes` and `helm` providers against whatever cluster a kubeconfig names: namespace, Secrets from sensitive variables, the chart. No cloud provider and no credentials in the code. Creating the cluster is a documented manual step, with an estimate of cost |
| CI | Existing jobs plus: chart lint, render and kubeconform; no-secrets scan; `terraform fmt -check` and `validate`; Trivy scan of the three images (fail on HIGH or CRITICAL with a fix available) |
| Release | A workflow on tags `v*` builds the three images, scans them, and pushes to `ghcr.io/<owner>` using the run's own `GITHUB_TOKEN`. It needs no repository secret and does nothing on pull requests or branches. A dependency-update config for Go, pip, npm, Docker and Actions |
| Local cluster | kind, built from source with `go install` into the scratchpad (no admin rights). The smoke test runs against the stub reviewer, then the cluster is deleted |

## Tickets

See [03-tickets.md](03-tickets.md), M3-01 to M3-09. Order: M3-01 chart, M3-02 dashboard resolver, M3-03 network policies, M3-04 chart checks, M3-05 Terraform, M3-06 CI, M3-07 release and dependency updates, M3-08 local cluster smoke test, M3-09 deploy docs and roadmap.

## Not in this milestone

Autoscaling on queue depth (needs a metrics stack, Milestone 4), TLS certificates and DNS (the owner's, see 09), a managed-database module, any state backend.
