#!/usr/bin/env bash
# Ticket M4-08: load test of the local Compose stack, on this machine only.
#
#   docker compose up -d --build           # stub reviewer, dry run (the .env.example defaults)
#   bash scripts/loadtest/run.sh smoke     # 3 requests: is everything wired up?
#   bash scripts/loadtest/run.sh all       # ramp, then spike, then a one-minute soak
#
# Profiles: smoke, ramp, spike, soak, all. Environment: TARGET (default
# http://127.0.0.1:8080, and nothing else is accepted), WEBHOOK_SECRET (default:
# the running gateway's), P95_MS (latency gate for the 95th percentile, default 500),
# DRAIN_SECONDS (how long to wait for the queue to empty, default 120).
#
# It refuses to run unless every worker is in dry run with no GitHub or model
# credentials, as scripts/smoke.sh does: the pull requests are made up. k6 runs
# from the pinned image in scripts/loadtest/Dockerfile. The verdict (nothing lost, nothing reviewed twice,
# queue drained) comes from the workers' own metrics and logs. Results go to
# logs/loadtest-<time>.json (git ignores logs/).
set -euo pipefail
cd "$(dirname "$0")/../.."
export MSYS_NO_PATHCONV=1

K6_IMAGE=$(sed -n 's/^FROM //p' scripts/loadtest/Dockerfile | head -1 | tr -d '\r')
[ -n "$K6_IMAGE" ] || { echo 'FAIL: no k6 image in scripts/loadtest/Dockerfile' >&2; exit 1; }
profile=${1:-smoke}
target=${TARGET:-http://127.0.0.1:8080}
drain=${DRAIN_SECONDS:-120}
fail() { echo "FAIL: $1" >&2; exit 1; }

PYTHON=python3; python3 -c "" >/dev/null 2>&1 || PYTHON=python
case "$profile" in smoke|ramp|spike|soak|all) ;; *) fail "unknown profile '$profile' (smoke, ramp, spike, soak, all)";; esac

# 1. Where the requests may go. Checked here and again inside the k6 script.
"$PYTHON" scripts/loadtest/guard.py "$target" >/dev/null || exit 2

command -v docker >/dev/null || fail "docker is not installed or not on PATH"
workers=$(docker compose ps --status running -q worker | tr -d '\r') || fail "docker compose failed"
[ -n "$workers" ] && [ -n "$(docker compose ps --status running -q gateway)" ] ||
  fail "the gateway and worker are not running. Start the stack with: docker compose up -d --build"

# 2. The stack must be the harmless one: dry run, no credentials, no provider.
check='
import os
from comment_poster import is_dry_run
if not is_dry_run():
    print("is in live mode (REVIEW_DRY_RUN is false)")
for name in ("GITHUB_TOKEN", "GITHUB_APP_ID", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
    if os.environ.get(name, "").strip():
        print("has " + name + " set")
if os.environ.get("REVIEW_PROVIDER", "").strip().lower() in ("claude", "gemini"):
    print("has a model provider chosen")
print("checked")
'
for id in $workers; do
  result=$(docker exec "$id" python -c "$check" | tr -d '\r') || fail "could not check the worker's configuration"
  [ "$result" = checked ] || fail "refusing to run: the worker $(printf '%s' "$result" | grep -v '^checked$' | tr '\n' ';'). The load test sends made-up pull requests and must not reach GitHub, Anthropic or Google (REVIEW_DRY_RUN=true, no credentials, no provider)"
done

secret=${WEBHOOK_SECRET:-}
[ -n "$secret" ] || secret=$(docker compose exec -T gateway printenv WEBHOOK_SECRET | tr -d '\r') || secret=
[ -n "$secret" ] || fail "WEBHOOK_SECRET is empty in the running gateway"

run_id="$(date +%s)$RANDOM"
out=$(mktemp -d "$PWD/.loadtest.XXXXXX"); trap 'rm -rf "$out"' EXIT
outw=$(cd "$out" && pwd -W 2>/dev/null || pwd)
scripts_dir=$(cd scripts && pwd -W 2>/dev/null || pwd)
mkdir -p logs

# Worker metrics: the worker image has python, the metrics port is not published.
fetch='import urllib.request;print(urllib.request.urlopen("http://127.0.0.1:9101/metrics",timeout=10).read().decode())'
snapshot() { # snapshot <prefix>
  local i=0 id
  for id in $workers; do i=$((i+1)); docker exec "$id" python -c "$fetch" | tr -d '\r' > "$out/$1-$i.txt" || fail "no metrics from a worker"; done
}
snapshot before
started=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# 3. k6. On Linux it shares the host's network; elsewhere (Docker Desktop) the
# in-container address of the same machine is host.docker.internal.
k6_target=$target
net=(--network host)
if [ "$(uname -s)" != Linux ]; then
  net=(--add-host host.docker.internal:host-gateway)
  k6_target=${target/127.0.0.1/host.docker.internal}
fi
echo "k6 $profile against $target (run $run_id)"
docker run --rm "${net[@]}" -v "$scripts_dir:/scripts:ro" -v "$outw:/out" \
  -e TARGET="$k6_target" -e WEBHOOK_SECRET="$secret" -e RUN_ID="$run_id" -e PROFILE="$profile" \
  -e P95_MS="${P95_MS:-500}" -e SUMMARY_FILE=/out/summary.json \
  "$K6_IMAGE" run --quiet /scripts/loadtest/webhook.js || k6_status=$?
[ -s "$out/summary.json" ] || fail "k6 wrote no summary"

# 4. Wait for the queue to empty, then judge.
echo "waiting up to ${drain}s for the queue to drain"
deadline=$((SECONDS + drain))
while :; do
  snapshot after
  if cat "$out"/after-*.txt | grep -E '^reviewloop_queue_(backlog|pending)_entries ' | awk '{s+=$2} END{exit s>0}'; then break; fi
  [ $SECONDS -lt $deadline ] || { echo "the queue did not drain in time"; break; }
  sleep 2
done
# Let the last job's log line reach docker.
sleep 2
i=0; logs=()
for id in $workers; do i=$((i+1)); docker logs --since "$started" "$id" > "$out/worker-$i.log" 2>&1; logs+=("$out/worker-$i.log"); done
result="logs/loadtest-$run_id.json"
# Relative paths: a Windows python does not understand /c/... ones.
rel=$(basename "$out")
befores=("$rel"/before-*.txt); afters=("$rel"/after-*.txt); logs=("$rel"/worker-*.log)
"$PYTHON" scripts/loadtest/check_run.py "$rel/summary.json" "$run_id" "$result" \
  --before "${befores[@]}" --after "${afters[@]}" --logs "${logs[@]}" && verdict=0 || verdict=1
echo "result: $result"
if [ "${k6_status:-0}" != 0 ]; then echo "k6 exited with $k6_status (a threshold failed or the run broke)"; verdict=1; fi
[ $verdict -eq 0 ] && echo "LOAD TEST PASSED" || { echo "LOAD TEST FAILED"; exit 1; }
