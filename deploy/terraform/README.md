# Terraform: ReviewLoop on any Kubernetes cluster

Ticket M3-05. **Nothing here has been applied.** It was validated and planned offline only (see "Checked" below).

## What it creates

In the cluster your kubeconfig names, and nothing else:

| Resource | What |
|---|---|
| `kubernetes_namespace_v1.reviewloop` | the namespace (default `reviewloop`) |
| `kubernetes_secret_v1.reviewloop` | the one Secret, `reviewloop-secrets`, with every credential you give it |
| `helm_release.reviewloop` | the chart in `../helm/reviewloop`: gateway, worker, api, dashboard, Redis and Postgres (with volumes), the network policies, and an Ingress for `/webhooks/github` |

It creates **no cloud resource**: no network, no cluster, no database, no load balancer, no DNS record, no certificate, and it contains no cloud provider and no credentials. The cluster, an ingress controller, DNS and TLS are steps you do by hand first; [docs/09-deploy.md](../../docs/09-deploy.md) lists them with their cost.

## Use

```sh
cd deploy/terraform
export TF_VAR_webhook_secret=$(openssl rand -hex 32)   # then the same for redis_password, postgres_password
terraform init
terraform plan  -var-file=../../../reviewloop.tfvars   # a file outside this repository
terraform apply -var-file=../../../reviewloop.tfvars
```

`terraform.tfvars.example` shows the variables. Any `*.tfvars` and every state file is ignored by git and refused by `scripts/check-no-secrets.sh`.

## Secrets and the state

The secret variables have no default and are marked `sensitive` (hidden in plan output). **They are stored in the Terraform state in plain text**, as for every Terraform-managed Secret. Keep the state out of the repository and use an encrypted remote backend for anything but a trial (add a `backend` block; none is configured here on purpose). Prefer not to put the GitHub App key in Terraform at all: create the Secret key by hand with `kubectl create secret generic ... --from-file=github-app.pem=...` instead, and leave `github_app_private_key` empty.

## Variables that matter

| Variable | Meaning |
|---|---|
| `kubeconfig_path`, `kube_context` | which cluster |
| `image_registry`, `image_tag` | where the images are (the release workflow pushes to `ghcr.io/<owner>`) |
| `ingress_host`, `ingress_class_name`, `ingress_tls_secret_name` | the public webhook address |
| `review_dry_run` | `"true"` (default) logs only; `"false"` posts comments |
| `review_provider` | `stub` (default when no key), `claude`, `gemini` |
| `github_app_id` + `github_app_private_key` | the worker authenticates as your GitHub App |
| `webhook_secret`, `redis_password`, `postgres_password` | required, at least 16 characters |

## Estimated cost

Terraform itself is free. What it installs needs a cluster. These are rough monthly figures for a small cluster on a large public cloud, from general knowledge and **not checked against any current price list**; check the provider's calculator before you commit to anything.

| Part | Rough cost per month |
|---|---|
| Managed Kubernetes control plane | free to about 75 USD (some providers charge per cluster, one has a free tier) |
| Two small worker nodes (2 vCPU, 4 GB each) | about 30 to 80 USD |
| One load balancer for the ingress controller | about 15 to 25 USD |
| Volumes (6 GB in this chart) | under 2 USD |
| Domain name | about 1 USD (10 to 15 USD a year) |
| TLS certificate (Let's Encrypt with cert-manager) | free |
| Review provider | Gemini free tier 0 USD (may use your diffs); Claude by token |
| Total, typical | about 50 to 180 USD, **before** any free credits |

A single small server running k3s costs far less (about 5 to 15 USD) and works with this chart; it is not covered by these files.

## Checked (offline)

`scripts/check-terraform.sh`: `terraform fmt -check`, `init -backend=false`, `validate`, a `plan` against a mock kubeconfig (nothing listens at its address) that must show exactly "3 to add, 0 to change, 0 to destroy" and no secret value, the input validation rules (short secrets, bad `review_dry_run` and `review_provider` are refused), and that no secret variable has a default or is missing `sensitive`. The same script runs in CI. `terraform apply` against a real cluster, provider behaviour during apply (for example `helm_release` waiting for pods) and destroy were **not** exercised, except against a local test cluster if the report says so.
