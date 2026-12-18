#!/usr/bin/env bash
# Test for ticket M1-10: scripts/smoke.sh, against a real compose stack.
#
# It uses its own compose project and an override file that sets every variable
# the test depends on, so a .env does not change the result. Stop any running
# stack first: the ports are the same. The worker's HTTP proxy points nowhere,
# so that no case here can reach GitHub or Anthropic even if smoke.sh is wrong.
set -euo pipefail
cd "$(dirname "$0")/.."

export COMPOSE_PROJECT_NAME=reviewloop-smoke-test
export COMPOSE_PATH_SEPARATOR=,
override=scripts/.smoke-test-override.yml
fake_bin=scripts/.smoke-test-bin
export COMPOSE_FILE="docker-compose.yml,$override"
unset WEBHOOK_SECRET
# Shell values override .env in compose. The password holds spaces and
# characters that are special to shells, .env files, URLs and redis.conf.
export REDIS_URL=redis://redis:6379/0
export REDIS_PASSWORD='smoke redis p@ss $x #1 "dq" '\''sq'\'' \ end'
export POSTGRES_PASSWORD=smoke-test-db-password

# Made-up values. The secret starts with "/" and holds spaces and shell
# characters, which signing must pass through unchanged.
secret='/smoke test $ecret & "quoted" 0123'
fake_token=smoke-test-not-a-token
fake_key=smoke-test-not-a-key

fail() { echo "FAIL: $1" >&2; [ -z "${out:-}" ] || printf -- '--- output ---\n%s\n' "$out" >&2; exit 1; }

# configure DRY_RUN TOKEN API_KEY GATEWAY_SECRET [WORKER_COMMAND]
configure() {
  local escaped=${4//\\/\\\\}
  escaped=${escaped//\"/\\\"}
  escaped=${escaped//\$/\$\$} # compose interpolation
  cat >"$override" <<EOF
services:
  gateway:
    environment:
      WEBHOOK_SECRET: "$escaped"
  worker:
    environment:
      REVIEW_DRY_RUN: "$1"
      GITHUB_TOKEN: "$2"
      GITHUB_APP_ID: "${APP_ID_OVERRIDE:-}"
      ANTHROPIC_API_KEY: "$3"
      GEMINI_API_KEY: "${GEMINI_KEY_OVERRIDE:-}"
      REVIEW_PROVIDER: "${PROVIDER_OVERRIDE:-}"
      HTTP_PROXY: http://127.0.0.1:9
      HTTPS_PROXY: http://127.0.0.1:9
EOF
  if [ -n "${5:-}" ]; then
    echo "    command: $5" >>"$override"
  fi
}

up() { docker compose up -d --build >/dev/null 2>&1 || fail "docker compose up failed"; }

cleanup() {
  [ ! -f "$override" ] || docker compose down >/dev/null 2>&1 || true
  rm -f "$override" "$fake_bin/openssl"
  [ ! -d "$fake_bin" ] || rmdir "$fake_bin"
}
trap cleanup EXIT

# run_smoke [VAR=value ...]: sets out, status and elapsed.
run_smoke() {
  local start=$SECONDS
  status=0
  out=$(env "$@" bash scripts/smoke.sh 2>&1) || status=$?
  elapsed=$((SECONDS - start))
  expect_hidden "$REDIS_PASSWORD"
}

expect_pass() {
  [ "$status" -eq 0 ] || fail "smoke.sh exited $status, expected success"
  [[ $out == *PASS* ]] || fail "no PASS line"
}

expect_fail() {
  [ "$status" -ne 0 ] || fail "smoke.sh succeeded, expected a failure"
  [[ $out == *"$1"* ]] || fail "output does not mention: $1"
}

expect_hidden() {
  [[ $out != *"$1"* ]] || { out=; fail "output contains a secret value"; }
}

delivery_of() { printf '%s\n' "$out" | grep -o 'smoke-[0-9][0-9-]*' | head -n 1; }

stream_length() { docker compose exec -T redis redis-cli XLEN reviews:jobs | tr -d '\r'; }

echo "== stack not up =="
configure true "" "" "$secret"
run_smoke
expect_fail "is not running"
echo "ok"

echo "== first run right after up =="
up
# Redis keeps its data between runs of this test (the project's volume stays).
baseline=$(stream_length)
run_smoke
expect_pass
expect_hidden "$secret"
[[ $out == *"signing with openssl"* ]] || echo "note: openssl not available here"
first=$(delivery_of)
echo "ok (${elapsed}s)"

echo "== second run in a row =="
run_smoke
expect_pass
second=$(delivery_of)
[ -n "$first" ] && [ "$first" != "$second" ] || fail "delivery IDs not unique: '$first' '$second'"
[ "$(stream_length)" = $((baseline + 2)) ] || fail "expected one job per run"
logs=$(docker compose logs --no-color --no-log-prefix worker)
for id in "$first" "$second"; do
  count=$(printf '%s\n' "$logs" | grep -F '"msg": "dry run: review comment not posted"' |
    grep -cF "\"delivery_id\": \"$id\"" || true)
  [ "$count" = 1 ] || fail "expected one review for $id, found $count"
done
echo "ok (${elapsed}s)"

echo "== redis password =="
reply=$(docker compose exec -T redis env -u REDISCLI_AUTH redis-cli ping 2>&1 | tr -d '\r')
[[ $reply == *NOAUTH* ]] || fail "unauthenticated PING was answered: $reply"
for service in redis gateway worker; do
  logs=$(docker compose logs --no-color "$service" 2>&1)
  [[ $logs != *"smoke redis p@ss"* ]] || fail "the $service log contains the Redis password"
done
id=$(docker compose ps -q redis | tr -d '\r')
args=$(docker inspect -f '{{json .Config.Entrypoint}} {{json .Config.Cmd}} {{json .Config.Healthcheck}}' "$id")
args+=$(docker top "$id")
[[ $args != *"smoke redis p@ss"* ]] ||
  fail "the Redis password is in the command, health check or process list"
echo "ok"

echo "== python signing when openssl does not work =="
mkdir -p "$fake_bin"
printf '#!/bin/sh\nexit 127\n' >"$fake_bin/openssl"
chmod +x "$fake_bin/openssl"
run_smoke "PATH=$PWD/$fake_bin:$PATH"
expect_pass
expect_hidden "$secret"
[[ $out == *"signing with python"* ]] || fail "python was not used"
echo "ok"

echo "== WEBHOOK_SECRET from the environment wins =="
run_smoke "WEBHOOK_SECRET=$secret"
expect_pass
expect_hidden "$secret"
before=$(stream_length)
run_smoke WEBHOOK_SECRET=wrong-smoke-secret
expect_fail "401"
expect_hidden wrong-smoke-secret
expect_hidden "$secret"
[ "$(stream_length)" = "$before" ] || fail "a rejected webhook was queued"
echo "ok"

refuses() {
  up
  before=$(stream_length)
  run_smoke
  expect_fail "$1"
  expect_fail "refusing to run"
  expect_hidden "$fake_token"
  expect_hidden "$fake_key"
  [ "$(stream_length)" = "$before" ] || fail "a webhook was sent to an unsafe worker"
}

echo "== refuses a live worker =="
configure false "" "" "$secret"
refuses "live mode"
echo "ok"

echo "== refuses a worker with a GitHub token =="
configure true "$fake_token" "" "$secret"
refuses "GITHUB_TOKEN"
echo "ok"

echo "== refuses a worker with an Anthropic key =="
configure true "" "$fake_key" "$secret"
refuses "ANTHROPIC_API_KEY"
echo "ok"

echo "== refuses a worker with a Gemini key =="
GEMINI_KEY_OVERRIDE=$fake_key configure true "" "" "$secret"
refuses "GEMINI_API_KEY"
echo "ok"

echo "== refuses a worker with REVIEW_PROVIDER=gemini =="
PROVIDER_OVERRIDE=gemini GEMINI_KEY_OVERRIDE=$fake_key configure true "" "" "$secret"
refuses "REVIEW_PROVIDER=gemini"
echo "ok"

echo "== empty webhook secret =="
configure true "" "" ""
up
run_smoke
expect_fail "WEBHOOK_SECRET is empty"
echo "ok"

echo "== no review within the limit =="
configure true "" "" "$secret" '["sleep", "infinity"]'
up
run_smoke
expect_fail "no review log line"
[ "$elapsed" -ge 25 ] && [ "$elapsed" -le 40 ] || fail "gave up after ${elapsed}s, expected about 30s"
echo "ok (${elapsed}s)"

echo "== worker stopped =="
docker compose stop worker >/dev/null 2>&1
run_smoke
expect_fail "worker is not running"
echo "ok"

echo "== all smoke test checks passed =="
