#!/usr/bin/env bash
# End-to-end smoke test (ticket M1-10): send a signed webhook to the running
# compose stack and wait for the worker's dry-run review log line.
#
#   cp .env.example .env
#   docker compose up -d --build
#   bash scripts/smoke.sh
#
# The webhook is signed with WEBHOOK_SECRET from the environment if it is set,
# otherwise with the value the running gateway was configured with (from .env).
# The fixture's repository is made up, so the script refuses to run unless the
# worker is in dry run with no GITHUB_TOKEN, no GITHUB_APP_ID and no ANTHROPIC_API_KEY or GEMINI_API_KEY, and no model provider chosen.
set -euo pipefail
cd "$(dirname "$0")/.."

limit=30 # seconds, for the whole run
SECONDS=0
gateway=http://127.0.0.1:8080
fixture=scripts/fixtures/pull_request.opened.json
review_message='dry run: review comment not posted'

fail() { echo "FAIL: $1" >&2; exit 1; }

# For curl, which reads 0 as "no limit".
seconds_left() { echo $((limit > SECONDS ? limit - SECONDS : 1)); }

command -v docker >/dev/null 2>&1 || fail "docker is not installed or not on PATH"
command -v curl >/dev/null 2>&1 || fail "curl is not installed or not on PATH"

for service in redis gateway worker; do
  ids=$(docker compose ps --status running -q "$service") ||
    fail "docker compose failed (see above). Is Docker running, and are REDIS_PASSWORD and POSTGRES_PASSWORD set in .env?"
  [ -n "$ids" ] ||
    fail "the $service is not running. Start the stack with: docker compose up -d --build"
done

# Checked inside each worker container, with the worker's own idea of dry run.
# Only names are printed, never values.
check='
import os
from comment_poster import is_dry_run
if not is_dry_run():
    print("is in live mode (REVIEW_DRY_RUN is false)")
for name in ("GITHUB_TOKEN", "GITHUB_APP_ID", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
    if os.environ.get(name, "").strip():
        print("has " + name + " set")
provider = os.environ.get("REVIEW_PROVIDER", "").strip().lower()
if provider in ("claude", "gemini"):
    print("has REVIEW_PROVIDER=" + provider)
print("checked")
'
for id in $(docker compose ps --status running -q worker | tr -d '\r'); do
  result=$(docker exec "$id" python -c "$check" | tr -d '\r') ||
    fail "could not check the worker's configuration"
  if [ "$result" != checked ]; then
    problems=$(printf '%s\n' "$result" | grep -v '^checked$' | tr '\n' ';')
    fail "refusing to run: the worker ${problems%;}. The smoke test uses a made-up pull request and must not reach GitHub, Anthropic or Google. Set REVIEW_DRY_RUN=true, leave GITHUB_TOKEN, GITHUB_APP_ID, ANTHROPIC_API_KEY and GEMINI_API_KEY empty and REVIEW_PROVIDER unset (or stub) in .env, then run: docker compose up -d"
  fi
done

secret=${WEBHOOK_SECRET:-}
secret_source="the environment"
if [ -z "$secret" ]; then
  secret_source="the running gateway"
  # printenv fails if the variable is not set at all.
  secret=$(docker compose exec -T gateway printenv WEBHOOK_SECRET) || secret=
fi
[ -n "$secret" ] ||
  fail "WEBHOOK_SECRET is empty in the running gateway. Set it in .env (see .env.example), then run: docker compose up -d"

# The HMAC key is handled as hex, which no shell or path conversion alters.
key_hex=$(printf '%s' "$secret" | od -An -v -tx1 | tr -d ' \r\n')
if openssl version >/dev/null 2>&1; then
  echo "signing with openssl (secret from $secret_source)"
  digest=$(openssl dgst -sha256 -mac HMAC -macopt "hexkey:$key_hex" "$fixture" |
    awk '{print $NF}' | tr -d '\r')
else
  python=
  for candidate in python3 python py; do
    # Running it rules out the Windows Store placeholder.
    if "$candidate" -c 'import hmac' >/dev/null 2>&1; then
      python=$candidate
      break
    fi
  done
  [ -n "$python" ] || fail "signing needs openssl or python, and neither works"
  echo "signing with python (secret from $secret_source)"
  digest=$(SMOKE_KEY_HEX=$key_hex "$python" -I -c '
import hashlib, hmac, os, sys
key = bytes.fromhex(os.environ["SMOKE_KEY_HEX"])
print(hmac.new(key, sys.stdin.buffer.read(), hashlib.sha256).hexdigest())
' <"$fixture" | tr -d '\r')
fi
[[ $digest =~ ^[0-9a-f]{64}$ ]] || fail "could not compute the webhook signature"

# Right after "up" the gateway may not be listening yet.
until [ "$(curl -s --noproxy '*' --max-time 2 -o /dev/null -w '%{http_code}' "$gateway/readyz" || true)" = 200 ]; do
  [ "$SECONDS" -lt "$limit" ] ||
    fail "the gateway at $gateway was not ready within $limit seconds. See: docker compose logs gateway redis"
  sleep 1
done

# New on every run, so that an earlier run's dedupe key and log lines don't count.
delivery_id="smoke-$(date +%s)-$$-$RANDOM$RANDOM"

# send HTTP_CODE STATUS: deliver the webhook and require that answer.
send() {
  local reply code
  reply=$(curl -sS --noproxy '*' --max-time "$(seconds_left)" -w '\n%{http_code}' \
    -H 'Content-Type: application/json' \
    -H 'X-GitHub-Event: pull_request' \
    -H "X-GitHub-Delivery: $delivery_id" \
    -H "X-Hub-Signature-256: sha256=$digest" \
    --data-binary "@$fixture" \
    "$gateway/webhooks/github") || fail "could not send the webhook to $gateway"
  code=${reply##*$'\n'}
  if [ "$code" = 401 ]; then
    fail "the gateway rejected the signature (401): the WEBHOOK_SECRET from $secret_source does not match the gateway's"
  fi
  [ "$code" = "$1" ] && [[ $reply == *"\"status\":\"$2\""* ]] ||
    fail "expected $1 \"$2\" from the gateway, got $code: ${reply%$'\n'*}"
  echo "gateway: $code $2"
}

echo "delivery ID: $delivery_id"
send 202 queued
send 200 duplicate

# Sets reviews to the number of review log lines for this delivery.
count_reviews() {
  local logs
  logs=$(docker compose logs --no-color --no-log-prefix --tail 1000 worker) ||
    fail "could not read the worker logs"
  reviews=$(printf '%s\n' "$logs" | grep -F "\"msg\": \"$review_message\"" |
    grep -cF "\"delivery_id\": \"$delivery_id\"" || true)
}

while count_reviews && [ "$reviews" -eq 0 ]; do
  [ "$SECONDS" -lt "$limit" ] ||
    fail "no review log line (\"$review_message\") for $delivery_id within $limit seconds. See: docker compose logs worker"
  sleep 1
done
found_after=$SECONDS

# Long enough for a second job, had one been queued, to be reviewed as well.
sleep 2
count_reviews
[ "$reviews" -eq 1 ] || fail "expected one review for $delivery_id, found $reviews"

echo "PASS: one review logged for $delivery_id after ${found_after}s; the duplicate was ignored"
