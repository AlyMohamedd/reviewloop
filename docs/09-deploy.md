# 09 Deploying ReviewLoop for real: what you must do by hand

Milestone 3 gives you a Helm chart ([deploy/helm/reviewloop](../deploy/helm/reviewloop)), Terraform ([deploy/terraform](../deploy/terraform)) and a release workflow. **None of it has touched a real cloud.** It was checked offline and on a local kind cluster ([08-plan-m3.md](08-plan-m3.md), `scripts/test-k8s.sh`). This page lists every step that needs your accounts, your money or your decisions, in order, with what each costs. Prices are rough, from general knowledge, **not checked against any current price list**: look at the provider's calculator before you start.

You can stop after any step. Steps 1 to 9 can be done with dry run on (the default): reviews are only logged, nothing is posted.

| # | Step | Needs | Rough cost |
|---|---|---|---|
| 1 | A cloud account (or one server) | you, a payment card | free to open; see 2 |
| 2 | A Kubernetes cluster | the account | 0 to 75 USD a month for the control plane, plus 30 to 80 for two small nodes; or 5 to 15 for one server with k3s |
| 3 | A network plugin that enforces NetworkPolicy | the cluster | usually free (an option to switch on) |
| 4 | An ingress controller and its load balancer | the cluster | about 15 to 25 USD a month |
| 5 | A domain name and a DNS record | a registrar | about 10 to 15 USD a year |
| 6 | A TLS certificate | the domain | free (Let's Encrypt via cert-manager) |
| 7 | Push a release tag so the images exist | your GitHub repository | free (public images); private images need a pull secret |
| 8 | Register the GitHub App | your GitHub account | free |
| 9 | `terraform apply` with your secrets | steps 1 to 8 | free; the state holds secrets |
| 10 | Check it with dry run on | | free |
| 11 | Go live | a decision | the review provider's price |

## 1. Cloud account

Open an account with any provider that offers managed Kubernetes (or a plain server). Turn on budget alerts at once. **Cost:** free to open. Some providers give a time-limited credit; read what happens when it ends.

## 2. Kubernetes cluster

Create a cluster of at least two nodes with about 2 vCPU and 4 GB each (the chart's requests total about 0.5 vCPU and 1 GB; its limits are higher). Get a kubeconfig that works with `kubectl get nodes`. The chart needs a default **StorageClass** (the managed ones have one) for the Redis and Postgres volumes (6 GB in all). **Cost:** the control plane is free on some providers and about 75 USD a month on others; two small nodes about 30 to 80 USD. A single server with k3s is much cheaper and works, with no managed high availability.

## 3. NetworkPolicy support

The chart ships policies (default deny; only the gateway reachable from the ingress controller; Redis and Postgres only from their clients). **Kubernetes ignores them unless the network plugin enforces them**, and several managed clusters need this switched on when the cluster is created. Check with the provider's documentation. Without it everything still works but the isolation is missing. (On kind's default plugin they were enforced in the local test.) **Cost:** none, usually.

## 4. Ingress controller

Install an ingress controller, for example ingress-nginx, with Helm. It creates one cloud load balancer. Note its namespace (`ingress-nginx` by default; set `ingress_controller_namespace` if it differs) and its IngressClass name (`ingress_class_name`). **Cost:** about 15 to 25 USD a month for the load balancer.

## 5. Domain and DNS

Pick a host name such as `reviewloop.example.com`, buy or use a domain, and point a DNS record at the load balancer's address or name. This host is `ingress_host`; the webhook URL becomes `https://<host>/webhooks/github`. **Cost:** about 10 to 15 USD a year for a domain; DNS hosting is often free.

## 6. TLS

GitHub delivers webhooks to HTTPS addresses and checks the certificate. Install cert-manager with a Let's Encrypt issuer, request a certificate for the host into a Secret (say `reviewloop-tls`) **in the namespace `reviewloop`** (create the namespace first, or let Terraform create it and apply twice), and set `ingress_tls_secret_name`. **Cost:** free.

## 7. Images

The release workflow builds, scans and pushes the three images when you push a tag:

```sh
git tag v0.1.0 && git push origin v0.1.0
```

They land at `ghcr.io/<your-account>/reviewloop-{gateway,worker,dashboard}:v0.1.0`. New GitHub packages are **private**: either make the three packages public in GitHub's package settings, or create an image pull secret in the namespace and set `image_pull_secret`. Set `image_registry` to `ghcr.io/<your-account>` (lower case) and `image_tag` to the tag. Nothing here has run on GitHub yet; the first tag is the first test of that workflow. **Cost:** free for public packages.

## 8. GitHub App

Follow [07-github-app-todo.md](07-github-app-todo.md) with these differences:

- **Webhook URL:** `https://<ingress_host>/webhooks/github`.
- **Webhook secret:** the value you will give Terraform as `webhook_secret` (`openssl rand -hex 32`).
- **Callback URL** (dashboard login): the dashboard has no public address. Use `http://127.0.0.1:3000/auth/callback` and open the dashboard with `kubectl -n reviewloop port-forward svc/dashboard 3000:3000`, then `http://127.0.0.1:3000`.
- Keep the private key **outside the repository**. The simplest route: give Terraform the key and the app ID (`github_app_private_key` read from a file with `TF_VAR_github_app_private_key="$(cat /path/key.pem)"`, and `github_app_id`), and protect the state (step 9), because the key is stored there. The worker then mounts it read-only at `/run/secrets/github-app.pem`. Leaving both empty makes the worker use `github_token` instead, which is not recommended for more than a trial.

**Cost:** free.

## 9. Apply

Keep your values in a file **outside** the repository (see `deploy/terraform/terraform.tfvars.example`) and the three required secrets in environment variables:

```sh
cd deploy/terraform
export TF_VAR_webhook_secret=...  TF_VAR_redis_password=...  TF_VAR_postgres_password=...
terraform init
terraform plan  -var-file=/path/to/reviewloop.tfvars
terraform apply -var-file=/path/to/reviewloop.tfvars
```

Leave `review_dry_run = "true"` (the default) and `review_provider = "stub"` for now. Remember: **the Terraform state contains the secrets.** Use an encrypted remote backend or keep the state file private and out of git; the repository's `.gitignore` and `scripts/check-no-secrets.sh` refuse state and `*.tfvars` files. **Cost:** nothing by itself.

## 10. Check it, still in dry run

1. `kubectl -n reviewloop get pods` shows everything Ready.
2. In the GitHub App's settings, "Advanced", press "Redeliver" on the ping, or open a pull request in a repository where the app is installed. The delivery should show 200 or 202.
3. `kubectl -n reviewloop logs deploy/worker` shows `dry run: review comment not posted`.
4. The dashboard through the port-forward lists the review.

If a delivery times out, the problem is DNS, the load balancer, TLS or the ingress class, not ReviewLoop. `kubectl -n reviewloop describe ingress gateway` is the place to look.

## 11. Go live

Set `review_dry_run = "false"`, choose a provider (`review_provider = "gemini"` or `"claude"` with its key in `gemini_api_key` or `anthropic_api_key`), and apply again. Comments are then posted to the pull requests of every repository the app is installed on. **Cost:** Claude is billed per token; Gemini's free tier costs nothing but **may use your diffs to improve Google's products**, so use it only on public or throwaway repositories.

## Monitoring and autoscaling (optional)

ReviewLoop exposes Prometheus metrics (gateway on 9100, worker on 9101; series in [02-spec.md](02-spec.md)). The chart does not install a monitoring stack: bring your own (for example kube-prometheus-stack, or your provider's managed Prometheus) and point it at the two Services.

1. Install the Prometheus Operator's stack in a namespace, by default `monitoring`. Pods of that namespace, and only that one, may reach the metrics ports (the chart's NetworkPolicy; `metrics_scrape_namespace` in Terraform, `metrics.scrapeNamespace` in Helm; empty closes them).
2. With the Operator, set `metrics_service_monitor = true` (`metrics.serviceMonitor.enabled`) and, if your Prometheus selects ServiceMonitors by label, add it under `metrics.serviceMonitor.labels` (kube-prometheus-stack wants `release: <its release name>`). Without the Operator, scrape `gateway:9100` and `worker:9101` by service discovery.
3. The alert rules and the Grafana dashboard of the local stack are under `observability/`; import them into your own stack. Alert delivery (Alertmanager receivers, paging) is yours.
4. Nothing here is verified against a real Prometheus: the chart is rendered, validated (including the ServiceMonitor against its CRD schema) and its metrics ports are checked on a local kind cluster; scraping by a real operator is not.

### Autoscaling the worker (optional, needs KEDA)

`autoscaling.enabled=true` renders a KEDA `ScaledObject` and `TriggerAuthentication` for the worker (min 1, never zero; max `autoscaling.maxReplicas`) on the unread entries of the job stream. This chart does not install KEDA: install it first (https://keda.sh), then set `autoscaling.kedaNamespace` to the namespace of its operator (default `keda`), which the NetworkPolicy then lets reach Redis on 6379 and nothing else. Not verified on a cluster: the objects are validated offline against their CRD schemas and by the chart rules; scaling up and down under a real queue was not run. With it on, KEDA owns the replica count. In Terraform: `autoscaling_enabled`, `autoscaling_max_replicas`.

### Tracing (optional)

`tracing.otlpEndpoint` (Terraform: `tracing_otlp_endpoint`; empty: off) sets `OTEL_EXPORTER_OTLP_ENDPOINT` on the gateway and worker. The chart does not open network egress to a collector: add a NetworkPolicy for your collector's namespace and port, or the spans are dropped (they never block a request or job). Not verified on a cluster.

## Running it

- **Updates:** push a new tag, change `image_tag`, apply. Dependabot proposes dependency and base-image updates weekly; the weekly scan fails when a new vulnerability with a fix appears.
- **Backups:** none are configured. Redis holds only the queue; Postgres holds the review records. Back up the Postgres volume with your provider's volume snapshots, or accept losing the history.
- **Single replicas:** Redis and Postgres are one pod each with a volume. The gateway, worker, api and dashboard can run more replicas (the queue's consumer group shares jobs), the data stores cannot without a different design.
- **Stopping the bill:** `terraform destroy` removes the namespace and volumes; then delete the cluster, the load balancer, the DNS record and the volumes in the provider's console. Check the console afterwards: a load balancer or volume left behind keeps billing.

## What was not verified

Everything on a real cloud: cluster creation, storage classes, load balancers, DNS, cert-manager, the GitHub workflows on GitHub (the release workflow in particular), image pulls from ghcr, GitHub's deliveries to the real webhook URL, and the GitHub App key mount in a pod. Checked locally: the chart renders and validates, the rules in `gateway/internal/chartcheck`, `terraform validate` and a mock plan, and a full deploy to a kind cluster with the stub reviewer (`scripts/test-k8s.sh`).
