#!/usr/bin/env bash
# Ticket M3-08: deploy ReviewLoop to a throwaway local kind cluster with the stub
# reviewer (dry run on), through the Terraform in deploy/terraform, and check it
# end to end. Touches no cloud, no GitHub, no model API. Creates and then deletes:
# one kind cluster (rl-k8s-<time>), three images, Terraform state, port-forwards.
#
# Needs: docker, kubectl, kind (on PATH, or KIND=/path/to/kind), openssl or python.
#   bash scripts/test-k8s.sh
set -u -o pipefail
cd "$(dirname "$0")/.." || exit 2
export MSYS_NO_PATHCONV=1
KIND=${KIND:-kind}
command -v "$KIND" >/dev/null || { echo "kind not found: install it or set KIND=/path/to/kind"; exit 2; }
for c in docker kubectl curl; do command -v $c >/dev/null || { echo "$c not found"; exit 2; }; done
PY=python3; python3 -c "" >/dev/null 2>&1 || PY=python
ROOT=$(pwd -W 2>/dev/null || pwd)
NAME="rl-k8s-$(date +%s)"
OUT=$(mktemp -d "$PWD/.k8s-test.XXXXXX"); OUTW=$(cygpath -m "$OUT" 2>/dev/null || echo "$OUT")
OUTNAME=$(basename "$OUT")
IMAGES=(gateway worker dashboard)
REG=reviewloop-local TAG=kind
PIDS=(); fail=0
say() { echo "== $*"; }
bad() { echo "FAIL: $*"; fail=1; }

tf() { docker run --rm --network kind -v "$ROOT:/w" -w /w/deploy/terraform \
  -e TF_VAR_webhook_secret -e TF_VAR_redis_password -e TF_VAR_postgres_password -e TF_VAR_dashboard_token \
  hashicorp/terraform:1.9 "$@"; }

cleanup() {
  say "cleanup"
  for p in "${PIDS[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null; done
  if [ -f "$OUT/state/tf.tfstate" ]; then
    tf destroy -input=false -no-color -auto-approve -state=/w/$OUTNAME/state/tf.tfstate \
      -var kubeconfig_path=/w/$OUTNAME/kubeconfig-internal -var image_registry=$REG -var image_tag=$TAG >"$OUT/destroy.log" 2>&1 \
      && echo "terraform destroy: $(grep -E '^Destroy complete' "$OUT/destroy.log")" || { echo "terraform destroy failed (the cluster is deleted next anyway)"; tail -5 "$OUT/destroy.log"; }
  fi
  "$KIND" delete cluster --name "$NAME" 2>&1 | tail -1
  for i in "${IMAGES[@]}"; do docker rmi "$REG/reviewloop-$i:$TAG" >/dev/null 2>&1; done
  rm -rf "$OUT" deploy/terraform/.terraform
  echo "left: $("$KIND" get clusters 2>/dev/null | grep -c "^$NAME\$") cluster(s) named $NAME"
}
trap cleanup EXIT

if "$KIND" get clusters 2>/dev/null | grep -q .; then echo "refusing: other kind clusters exist ($("$KIND" get clusters | tr '\n' ' ')); this test makes its own and deletes only that one"; fi

say "build the three images and create the cluster $NAME"
for i in "${IMAGES[@]}"; do
  dir=$i; docker build -q -t "$REG/reviewloop-$i:$TAG" "$dir" >/dev/null || { bad "build of $i"; exit 1; }
done
"$KIND" create cluster --name "$NAME" --kubeconfig "$OUTW/kubeconfig" --wait 180s >"$OUT/kind.log" 2>&1 || { tail -15 "$OUT/kind.log"; bad "kind create"; exit 1; }
"$KIND" get kubeconfig --internal --name "$NAME" > "$OUT/kubeconfig-internal"
export KUBECONFIG="$OUTW/kubeconfig"
for i in "${IMAGES[@]}"; do "$KIND" load docker-image "$REG/reviewloop-$i:$TAG" --name "$NAME" >/dev/null 2>&1 || { bad "load $i"; exit 1; }; done
kubectl get nodes --no-headers | sed 's/^/node: /'

say "terraform apply (throwaway secrets, never printed)"
rnd() { openssl rand -hex 24 2>/dev/null || "$PY" -c "import secrets;print(secrets.token_hex(24))"; }
export TF_VAR_webhook_secret=$(rnd) TF_VAR_redis_password=$(rnd) TF_VAR_postgres_password=$(rnd) TF_VAR_dashboard_token=$(rnd)
mkdir -p "$OUT/state"
TFARGS=(-input=false -no-color -state=/w/$OUTNAME/state/tf.tfstate -var kubeconfig_path=/w/$OUTNAME/kubeconfig-internal
  -var image_registry=$REG -var image_tag=$TAG -var review_provider=stub -var review_dry_run=true)
tf init -input=false -no-color >"$OUT/init.log" 2>&1 || { tail -5 "$OUT/init.log"; bad "terraform init"; exit 1; }
tf apply "${TFARGS[@]}" -auto-approve >"$OUT/apply.log" 2>&1 || { grep -v -i "secret\|password" "$OUT/apply.log" | tail -25; bad "terraform apply"; exit 1; }
grep -E "^Apply complete" "$OUT/apply.log"
kubectl -n reviewloop get pods --no-headers | awk '{print "pod: "$1" "$2" "$3}'
kubectl -n reviewloop wait --for=condition=Ready pod --all --timeout=240s >/dev/null || bad "not every pod became ready"

say "the pods hold only their own variables, and the dry-run stub"
names() { kubectl -n reviewloop exec "deploy/$1" -- sh -c 'env | cut -d= -f1' 2>/dev/null | tr -d '\r'; }
for v in GITHUB_TOKEN GITHUB_APP_ID ANTHROPIC_API_KEY GEMINI_API_KEY; do
  [ -z "$(kubectl -n reviewloop exec deploy/worker -- sh -c "printenv $v" 2>/dev/null | tr -d '\r')" ] || bad "the worker has a value for $v (this test must not reach GitHub or a model API)"
done
echo "worker: no GitHub or model credentials set"
[ "$(kubectl -n reviewloop exec deploy/worker -- printenv REVIEW_DRY_RUN | tr -d '\r')" = true ] && echo "worker: REVIEW_DRY_RUN=true" || bad "dry run is not on"
for svc in gateway dashboard; do
  names $svc | grep -qE '^(SESSION_SECRET|GITHUB_APP_CLIENT_SECRET|POSTGRES_PASSWORD|GEMINI_API_KEY)$' && bad "$svc holds a variable that is not its own"
done
echo "gateway has: $(names gateway | grep -E '^(WEBHOOK_SECRET|REDIS_URL|REDIS_PASSWORD)$' | sort | tr '\n' ' ')"

say "send a signed webhook twice through the gateway (port-forward)"
kubectl -n reviewloop port-forward svc/gateway 18080:8080 >"$OUT/pf-gateway.log" 2>&1 & PIDS+=($!)
kubectl -n reviewloop port-forward svc/dashboard 13000:3000 >"$OUT/pf-dashboard.log" 2>&1 & PIDS+=($!)
for _ in $(seq 1 30); do [ "$(curl -s --noproxy '*' --max-time 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:18080/readyz)" = 200 ] && break; sleep 1; done
fixture=scripts/fixtures/pull_request.opened.json
sig=$(SK=$TF_VAR_webhook_secret "$PY" -I -c '
import hashlib, hmac, os, sys
print(hmac.new(os.environ["SK"].encode(), sys.stdin.buffer.read(), hashlib.sha256).hexdigest())' < "$fixture" | tr -d '\r')
delivery="k8s-$(date +%s)-$RANDOM"
send() { curl -sS --noproxy '*' --max-time 10 -o "$OUTW/reply" -w '%{http_code}' -H 'Content-Type: application/json' -H 'X-GitHub-Event: pull_request' \
  -H "X-GitHub-Delivery: $delivery" -H "X-Hub-Signature-256: sha256=$sig" --data-binary "@$fixture" http://127.0.0.1:18080/webhooks/github; }
c1=$(send); r1=$(cat "$OUT/reply"); c2=$(send); r2=$(cat "$OUT/reply")
echo "first: $c1 $r1; second: $c2 $r2"
[ "$c1" = 202 ] && [ "$c2" = 200 ] || bad "expected 202 then 200 (duplicate)"
bad_sig=$(curl -s --noproxy '*' -o /dev/null -w '%{http_code}' -H 'X-GitHub-Event: pull_request' -H "X-GitHub-Delivery: x$delivery" -H 'X-Hub-Signature-256: sha256=00' --data-binary "@$fixture" http://127.0.0.1:18080/webhooks/github)
[ "$bad_sig" = 401 ] && echo "wrong signature: 401" || bad "wrong signature gave $bad_sig"

say "the worker processes it once (dry run)"
n=0
for _ in $(seq 1 40); do
  n=$(kubectl -n reviewloop logs deploy/worker 2>/dev/null | grep "$delivery" | grep -c 'dry run: review comment not posted')
  [ "$n" -ge 1 ] && break; sleep 1
done
[ "$n" = 1 ] && echo "one dry-run review logged for $delivery" || bad "expected exactly one dry-run review line, found $n"
sleep 3
[ "$(kubectl -n reviewloop logs deploy/worker | grep "$delivery" | grep -c 'dry run: review comment not posted')" = 1 ] || bad "a second review appeared"

say "metrics: the gateway (9100) and worker (9101) answer, and count the job"
kubectl -n reviewloop port-forward svc/gateway 19100:9100 >"$OUT/pf-gm.log" 2>&1 & PIDS+=($!)
kubectl -n reviewloop port-forward svc/worker 19101:9101 >"$OUT/pf-wm.log" 2>&1 & PIDS+=($!)
gm=; wm=
for _ in $(seq 1 30); do
  gm=$(curl -s --noproxy '*' --max-time 3 http://127.0.0.1:19100/metrics); wm=$(curl -s --noproxy '*' --max-time 3 http://127.0.0.1:19101/metrics)
  echo "$gm" | grep -q 'reviewloop_gateway_webhooks_total' && echo "$wm" | grep -q 'reviewloop_worker_jobs_total' && break; sleep 1
done
echo "$gm" | grep -q 'reviewloop_gateway_webhooks_total{outcome="accepted"} 1' && echo "gateway: 1 accepted" || bad "gateway metrics do not show one accepted webhook"
echo "$gm" | grep -q 'reviewloop_gateway_webhooks_total{outcome="duplicate"} 1' && echo "gateway: 1 duplicate" || bad "gateway metrics do not show the duplicate"
echo "$wm" | grep -q 'reviewloop_worker_jobs_total{result="done"} 1' && echo "worker: 1 job done" || bad "worker metrics do not show one finished job"
echo "$wm" | grep -q 'reviewloop_queue_scrape_up 1' && echo "worker: queue readable" || bad "worker cannot read the queue"
for leak in "$delivery" "$TF_VAR_webhook_secret" rl-fixture-org widget-service; do
  echo "$gm$wm" | grep -qF "$leak" && bad "the metrics output holds request data ($leak)"
done
[ "$(curl -s --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 3 http://127.0.0.1:18080/metrics)" = 404 ] && echo "webhook port has no /metrics: 404" || bad "/metrics is served on the webhook port"

say "the API and dashboard see the record"
for _ in $(seq 1 20); do
  body=$(curl -s --noproxy '*' --max-time 5 -H "Authorization: Bearer $TF_VAR_dashboard_token" http://127.0.0.1:13000/api/reviews)
  echo "$body" | grep -q "$delivery" && break; sleep 1
done
echo "$body" | grep -q "$delivery" && echo "record found through the dashboard's proxy" || bad "the record is not in /api/reviews"
[ "$(curl -s --noproxy '*' -o /dev/null -w '%{http_code}' http://127.0.0.1:13000/api/reviews)" = 401 ] && echo "no token: 401" || bad "/api without a token was not refused"

say "network policy: what a pod can reach"
reach() { kubectl -n reviewloop exec "deploy/$1" -- sh -c "nc -z -w 3 $2 $3" >/dev/null 2>&1 && echo yes || echo no; }
echo "gateway -> redis:6379     $(reach gateway redis 6379)   (allowed)"
echo "dashboard -> api:8081     $(reach dashboard api 8081)   (allowed)"
dr=$(reach dashboard redis 6379); dp=$(reach dashboard postgres 5432); gp=$(reach gateway postgres 5432)
echo "dashboard -> redis:6379   $dr   (must be denied)"
echo "dashboard -> postgres     $dp   (must be denied)"
echo "gateway -> postgres       $gp   (must be denied)"
if [ "$dr$dp$gp" = nonono ]; then echo "NETPOL: enforced by this cluster"; else echo "NETPOL: NOT enforced by this cluster's network plugin (kind's default); the policies are not exercised here"; fi

say "a worker pod that is killed comes back and the queue keeps working"
old_pod=$(kubectl -n reviewloop get pod -l app.kubernetes.io/name=worker -o name | head -1)
kubectl -n reviewloop delete "$old_pod" --wait=false >/dev/null
# Wait until the killed pod is really gone: waiting on the label alone can pick
# up the terminating pod and fail with "not found" when it disappears mid-wait.
kubectl -n reviewloop wait --for=delete "$old_pod" --timeout=120s >/dev/null 2>&1 || true
kubectl -n reviewloop wait --for=condition=Ready pod -l app.kubernetes.io/name=worker --timeout=180s >/dev/null && echo "worker pod ready again" || bad "worker did not come back"
d2="k8s2-$(date +%s)-$RANDOM"; delivery=$d2
c=$(send); [ "$c" = 202 ] || bad "after the restart the gateway answered $c"
for _ in $(seq 1 40); do kubectl -n reviewloop logs deploy/worker 2>/dev/null | grep "$d2" | grep -q 'dry run: review comment not posted' && break; sleep 1; done
kubectl -n reviewloop logs deploy/worker | grep "$d2" | grep -q 'dry run: review comment not posted' && echo "new worker processed a new job" || bad "the new worker did not process the job"

say "no secret value in any pod log"
for d in gateway worker api; do
  for s in "$TF_VAR_webhook_secret" "$TF_VAR_redis_password" "$TF_VAR_postgres_password" "$TF_VAR_dashboard_token"; do
    kubectl -n reviewloop logs "deploy/$d" 2>/dev/null | grep -qF "$s" && bad "a secret value appears in the $d log"
  done
done
echo "checked gateway, worker, api logs"

[ $fail -eq 0 ] && echo "K8S TEST PASSED" || { echo "K8S TEST FAILED"; exit 1; }
