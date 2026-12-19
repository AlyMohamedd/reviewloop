#!/usr/bin/env bash
# Ticket M3-05: Terraform checks that need no cloud account and no cluster:
# fmt, validate, a plan against a MOCK kubeconfig (nothing listens there; the
# plan creates nothing), and the input validation rules. Uses terraform from
# PATH, else the hashicorp/terraform:1.9 Docker image.
set -u -o pipefail
cd "$(dirname "$0")/.." || exit 2
ROOT=$(pwd -W 2>/dev/null || pwd)
export MSYS_NO_PATHCONV=1
PYTHON=python3; python3 -c "" >/dev/null 2>&1 || PYTHON=python
MOCK=$(mktemp -d "$PWD/deploy/terraform/.mock.XXXXXX"); trap 'rm -rf "$MOCK"' EXIT
tf() { # tf [docker -e options via ENVS] args...
  if command -v terraform >/dev/null; then (cd deploy/terraform && terraform "$@")
  else docker run --rm -v "$ROOT:/w" -w /w/deploy/terraform \
    -e TF_VAR_webhook_secret -e TF_VAR_redis_password -e TF_VAR_postgres_password hashicorp/terraform:1.9 "$@"; fi
}
cat > "$MOCK/kubeconfig" <<'KC'
apiVersion: v1
kind: Config
clusters:
- name: mock
  cluster: {server: "https://127.0.0.1:1", insecure-skip-tls-verify: true}
users:
- name: mock
  user: {token: "mock-token-not-real"}
contexts:
- name: mock
  context: {cluster: mock, user: mock}
current-context: mock
KC
MOCKREL=.mock.$(basename "$MOCK" | cut -d. -f3)
fail=0
export TF_VAR_webhook_secret=mock-webhook-secret-0123456789 TF_VAR_redis_password=mock-redis-password-0123 TF_VAR_postgres_password=mock-pg-password-0123456

echo "== terraform fmt -check"; tf fmt -check -recursive -diff || fail=1
echo "== terraform init -backend=false"; tf init -backend=false -input=false -no-color >/dev/null || fail=1
echo "== terraform validate"; tf validate -no-color || fail=1
echo "== terraform plan against a mock kubeconfig"
out=$(tf plan -input=false -no-color -var "kubeconfig_path=$MOCKREL/kubeconfig" 2>&1) || { echo "$out" | tail -20; fail=1; }
echo "$out" | grep -E "^Plan:" 
echo "$out" | grep -q "^Plan: 3 to add, 0 to change, 0 to destroy" || { echo "unexpected plan"; fail=1; }
for r in kubernetes_namespace_v1.reviewloop kubernetes_secret_v1.reviewloop helm_release.reviewloop; do
  echo "$out" | grep -q "# $r will be created" || { echo "missing $r in the plan"; fail=1; }
done
if echo "$out" | grep -q "mock-webhook-secret\|mock-redis-password\|mock-pg-password"; then echo "a secret value appears in the plan output"; fail=1; fi
echo "== input validation refuses bad values"
for v in "webhook_secret=short" "review_dry_run=maybe" "review_provider=openai"; do
  if tf plan -input=false -no-color -var "kubeconfig_path=$MOCKREL/kubeconfig" -var "$v" >/dev/null 2>&1; then echo "accepted: $v"; fail=1; else echo "refused: ${v%%=*}"; fi
done
echo "== no default for any secret, all of them sensitive"
"$PYTHON" - <<'PY' || fail=1
import re, sys
text = open("deploy/terraform/variables.tf", encoding="utf-8").read()
blocks = re.findall(r'variable "(\w+)" \{(.*?)\n\}', text, re.S)
secret = re.compile(r"(secret|password|token|api_key|private_key|client_id)")
bad = []
for name, body in blocks:
    if secret.search(name) and name not in ("image_pull_secret", "ingress_tls_secret_name"):  # names of Secrets, not values
        if "sensitive   = true" not in body: bad.append(name + ": not sensitive")
        d = re.search(r'default\s*=\s*(.+)', body)
        if d and d.group(1).strip() != '""': bad.append(name + ": has a default")
print("secret variables checked:", sum(1 for n, _ in blocks if secret.search(n) and n not in ("image_pull_secret", "ingress_tls_secret_name")))
sys.exit("\n".join(bad) if bad else 0)
PY
[ $fail -eq 0 ] && echo "TERRAFORM CHECKS PASSED" || { echo "TERRAFORM CHECKS FAILED"; exit 1; }
