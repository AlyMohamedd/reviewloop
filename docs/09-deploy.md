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
- Keep the private key **outside the repository**. You can hand it to Terraform (`github_app_private_key`, which puts it in the state) or add it to the Secret by hand (recommended): `kubectl -n reviewloop create secret generic ...` is not enough because Terraform owns the Secret; instead leave the variable empty, and after the apply run `kubectl -n reviewloop patch secret reviewloop-secrets --type merge -p "{\"stringData\":{\"github-app.pem\":\"$(cat key.pem)\"}}"` from a shell where you can see the file, and set `github_app_id` so the worker mounts it. (Terraform will want to remove the key on the next apply; set the variable then.)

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

## Running it

- **Updates:** push a new tag, change `image_tag`, apply. Dependabot proposes dependency and base-image updates weekly; the weekly scan fails when a new vulnerability with a fix appears.
- **Backups:** none are configured. Redis holds only the queue; Postgres holds the review records. Back up the Postgres volume with your provider's volume snapshots, or accept losing the history.
- **Single replicas:** Redis and Postgres are one pod each with a volume. The gateway, worker, api and dashboard can run more replicas (the queue's consumer group shares jobs), the data stores cannot without a different design.
- **Stopping the bill:** `terraform destroy` removes the namespace and volumes; then delete the cluster, the load balancer, the DNS record and the volumes in the provider's console. Check the console afterwards: a load balancer or volume left behind keeps billing.

## What was not verified

Everything on a real cloud: cluster creation, storage classes, load balancers, DNS, cert-manager, the GitHub workflows on GitHub (the release workflow in particular), image pulls from ghcr, GitHub's deliveries to the real webhook URL, and the GitHub App key mount in a pod. Checked locally: the chart renders and validates, the rules in `gateway/internal/chartcheck`, `terraform validate` and a mock plan, and a full deploy to a kind cluster with the stub reviewer (`scripts/test-k8s.sh`).
