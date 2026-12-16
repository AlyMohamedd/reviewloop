#!/usr/bin/env bash
# Test for tickets H-02 and G-06: what Redis and Postgres hold survives "docker
# compose down" followed by "up", and the death of either server.
#
#   cp .env.example .env
#   bash scripts/test-durability.sh
#
# Done when: a job queued while the worker is stopped survives down and up and is
# then processed, and its record survives down, up and a killed Postgres. Takes a
# few minutes, as it waits for the 60 second reclaim.
#
# It runs in a new compose project of its own, from docker-compose.yml alone, and
# at the end removes that project with its volumes. No other project or volume is
# touched. Stop any running stack first: the ports are the same. It sends signed
# webhooks for a made-up pull request, so like smoke.sh it refuses to run unless
# the worker is in dry run with no GITHUB_TOKEN and no ANTHROPIC_API_KEY or
# GEMINI_API_KEY, and no model provider chosen.
set -euo pipefail
cd "$(dirname "$0")/.."

# Always a new name, whatever COMPOSE_PROJECT_NAME says, and given to every
# compose command.
project="rl-g06-$(date +%s)-$$-$RANDOM"
export COMPOSE_PROJECT_NAME=$project
# This file alone: no override file may point the test at another volume.
export COMPOSE_FILE=docker-compose.yml
# The compose Redis and Postgres, whatever .env says.
export REDIS_URL=redis://redis:6379/0
export POSTGRES_HOST=postgres POSTGRES_PORT=5432
export POSTGRES_USER=reviewloop POSTGRES_DB=reviewloop
unset COMPOSE_PROFILES

compose() { docker compose -p "$project" "$@"; }

gateway=http://127.0.0.1:8080
fixture=scripts/fixtures/pull_request.opened.json
review_message='dry run: review comment not posted'
lost_worker=durability-test-lost-worker

fail() { echo "FAIL: $1" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || fail "docker is not installed or not on PATH"
command -v curl >/dev/null 2>&1 || fail "curl is not installed or not on PATH"

# The cleanup removes volumes, so everything under this name must be our own:
# nothing with it may exist yet.
filter="label=com.docker.compose.project=$project"
existing=$(docker ps -aq --filter "$filter") ||
  fail "could not list containers. Is Docker running?"
existing+=$(docker volume ls -q --filter "$filter") || fail "could not list volumes"
existing+=$(docker volume ls -q --filter "name=$project") || fail "could not list volumes"
existing+=$(docker network ls -q --filter "$filter") || fail "could not list networks"
existing+=$(docker images -q --filter "$filter") || fail "could not list images"
[ -z "$existing" ] ||
  fail "refusing to run: the compose project $project already exists, and this run did not create it"

# "down -v" also removes a volume the file gives a fixed name, so each volume must
# be a bare key. The file is read as text: the resolved configuration would hold
# the passwords.
foreign=$(tr -d '\r' <docker-compose.yml | awk '
  /^(include|name):/ || /^[ ]+(extends|container_name):/ { print }
  /^[^ #]/ { in_volumes = /^volumes:[ \t]*$/; if (/^volumes:/ && !in_volumes) print; next }
  in_volumes && !/^[ \t]*(#.*)?$/ && !/^  [A-Za-z0-9_.-]+:[ \t]*$/ { print }')
[ -z "$foreign" ] ||
  fail "refusing to run: docker-compose.yml may use something that is not this test project's own: $foreign"

# The stack publishes these. Something already there is another stack.
for port in 6379 5432 8080 8081 3000; do
  if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
    fail "port $port is in use. Stop whatever is listening on it first"
  fi
done

cleanup() {
  local status=$?
  if [ "$status" -ne 0 ]; then
    echo "--- last log lines ---" >&2
    compose logs --no-color --tail 30 >&2 || true
  fi
  # -v only ever applies to the project this run created.
  compose down -v --rmi local >/dev/null 2>&1 ||
    echo "warning: could not remove the test project $project" >&2
}
trap cleanup EXIT

echo "== compose project $project =="
compose build >/dev/null 2>&1 || fail "docker compose build failed"

echo "== the worker must be in dry run without credentials =="
# Checked in a worker container, with the worker's own idea of dry run, before
# anything is started or sent. Only names are printed, never values.
check='
import os
from comment_poster import is_dry_run
if not is_dry_run():
    print("is in live mode (REVIEW_DRY_RUN is false)")
for name in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
    if os.environ.get(name, "").strip():
        print("has " + name + " set")
provider = os.environ.get("REVIEW_PROVIDER", "").strip().lower()
if provider in ("claude", "gemini"):
    print("has REVIEW_PROVIDER=" + provider)
print("checked")
'
result=$(compose run --rm --no-deps -T worker python -c "$check" 2>/dev/null | tr -d '\r') ||
  fail "could not check the worker's configuration"
if [ "$result" != checked ]; then
  problems=$(printf '%s\n' "$result" | grep -v '^checked$' | tr '\n' ';')
  fail "refusing to run: the worker ${problems%;}. The test uses a made-up pull request and must not reach GitHub, Anthropic or Google. Set REVIEW_DRY_RUN=true, leave GITHUB_TOKEN, ANTHROPIC_API_KEY and GEMINI_API_KEY empty and REVIEW_PROVIDER unset (or stub) in .env"
fi
echo "ok"

redis() { compose exec -T redis redis-cli "$@" | tr -d '\r'; }

# Over the container's own socket, which asks for no password.
sql() {
  compose exec -T postgres psql -U reviewloop -d reviewloop -At -v ON_ERROR_STOP=1 -c "$1" |
    tr -d '\r'
}

worker_logs() { compose logs --no-color --no-log-prefix worker; }

# wait_until SECONDS DESCRIPTION COMMAND...
wait_until() {
  local deadline=$((SECONDS + $1)) what=$2
  shift 2
  until "$@"; do
    [ "$SECONDS" -lt "$deadline" ] || fail "timed out waiting for $what"
    sleep 1
  done
}

gateway_ready() {
  [ "$(curl -s --noproxy '*' --max-time 2 -o /dev/null -w '%{http_code}' "$gateway/readyz" || true)" = 200 ]
}

group_exists() { [[ $(redis XINFO GROUPS reviews:jobs 2>/dev/null) == *reviewers* ]]; }

# --wait: until every health check passes, so that Postgres has finished creating
# its database before anything here takes it down.
up() {
  compose up -d --wait --wait-timeout 180 >/dev/null 2>&1 || fail "docker compose up failed"
  wait_until 60 "the gateway to be ready" gateway_ready
}

stop_worker() { compose stop worker >/dev/null 2>&1 || fail "could not stop the worker"; }

# down_and_up: remove the containers, keep the volumes, start again.
down_and_up() {
  compose down >/dev/null 2>&1 || fail "docker compose down failed"
  [ -z "$(compose ps -aq)" ] || fail "containers remain after down"
  up
}

# recorded DELIVERY_ID: Postgres holds it as completed, with its review.
recorded() {
  [ "$(sql "SELECT count(*) FROM jobs j JOIN reviews r ON r.job_id = j.id
            WHERE j.delivery_id = '$1' AND j.status = 'completed'")" = 1 ]
}

# Every stored row, to compare before and after.
records() {
  sql "SELECT * FROM schema_migrations ORDER BY version"
  sql "SELECT * FROM jobs ORDER BY id"
  sql "SELECT * FROM reviews ORDER BY id"
  sql "SELECT * FROM findings ORDER BY review_id, position"
}

not_written() {
  worker_logs | grep -F '"msg": "record not written' | grep -qF "\"delivery_id\": \"$1\""
}

up
wait_until 60 "the worker to create the consumer group" group_exists

secret=$(compose exec -T gateway printenv WEBHOOK_SECRET) || secret=
[ -n "$secret" ] || fail "WEBHOOK_SECRET is empty in the gateway. Set it in .env (see .env.example)"
key_hex=$(printf '%s' "$secret" | od -An -v -tx1 | tr -d ' \r\n')
if openssl version >/dev/null 2>&1; then
  digest=$(openssl dgst -sha256 -mac HMAC -macopt "hexkey:$key_hex" "$fixture" |
    awk '{print $NF}' | tr -d '\r')
else
  python=
  for candidate in python3 python py; do
    if "$candidate" -c 'import hmac' >/dev/null 2>&1; then
      python=$candidate
      break
    fi
  done
  [ -n "$python" ] || fail "signing needs openssl or python, and neither works"
  digest=$(SMOKE_KEY_HEX=$key_hex "$python" -I -c '
import hashlib, hmac, os, sys
key = bytes.fromhex(os.environ["SMOKE_KEY_HEX"])
print(hmac.new(key, sys.stdin.buffer.read(), hashlib.sha256).hexdigest())
' <"$fixture" | tr -d '\r')
fi
[[ $digest =~ ^[0-9a-f]{64}$ ]] || fail "could not compute the webhook signature"

# send DELIVERY_ID HTTP_CODE STATUS: deliver the webhook and require that answer.
send() {
  local reply code
  reply=$(curl -sS --noproxy '*' --max-time 10 -w '\n%{http_code}' \
    -H 'Content-Type: application/json' \
    -H 'X-GitHub-Event: pull_request' \
    -H "X-GitHub-Delivery: $1" \
    -H "X-Hub-Signature-256: sha256=$digest" \
    --data-binary "@$fixture" \
    "$gateway/webhooks/github") || fail "could not send the webhook to $gateway"
  code=${reply##*$'\n'}
  [ "$code" = "$2" ] && [[ $reply == *"\"status\":\"$3\""* ]] ||
    fail "expected $2 \"$3\" for $1, got $code: ${reply%$'\n'*}"
  echo "gateway: $code $3 ($1)"
}

# Sets reviews to the number of review log lines for a delivery.
count_reviews() {
  local logs
  logs=$(worker_logs) || fail "could not read the worker logs"
  reviews=$(printf '%s\n' "$logs" | grep -F "\"msg\": \"$review_message\"" |
    grep -cF "\"delivery_id\": \"$1\"" || true)
}

reviewed() { count_reviews "$1" && [ "$reviews" -ge 1 ]; }

# attempt DELIVERY_ID: the attempt number on the delivery's review log line.
attempt() {
  worker_logs | grep -F "\"msg\": \"$review_message\"" | grep -F "\"delivery_id\": \"$1\"" |
    grep -o '"attempt": [0-9]*' | awk '{print $2}'
}

nothing_pending() { [ "$(redis XPENDING reviews:jobs reviewers | head -n 1)" = 0 ]; }

# expect_ttl DELIVERY_ID: its dedupe key exists, with at most the 24 hours it
# started with and not much less.
expect_ttl() {
  local ttl
  ttl=$(redis TTL "dedupe:$1")
  [ "$ttl" -gt 85000 ] && [ "$ttl" -le 86400 ] || fail "dedupe:$1 has TTL $ttl"
}

run="durability-$(date +%s)-$$-$RANDOM"
pending_id=$run-pending
queued_id=$run-queued
killed_id=$run-killed

echo "== queue jobs while the worker is stopped =="
stop_worker
send "$pending_id" 202 queued
# Take that job as a worker would, and never acknowledge it.
taken=$(redis XREADGROUP GROUP reviewers "$lost_worker" COUNT 1 STREAMS reviews:jobs '>')
[[ $taken == *"$pending_id"* ]] || fail "could not take the job: $taken"
send "$queued_id" 202 queued
[[ $(redis XPENDING reviews:jobs reviewers - + 10) == *"$lost_worker"* ]] ||
  fail "the taken job is not pending"
redis XADD reviews:dead '*' payload "$run-dead" error "durability test entry" >/dev/null
jobs_before=$(redis XRANGE reviews:jobs - +)
dead_before=$(redis XRANGE reviews:dead - +)
[[ $jobs_before == *"$queued_id"* && $dead_before == *"$run-dead"* ]] || fail "setup failed"
expect_ttl "$pending_id"
expect_ttl "$queued_id"
count_reviews "$queued_id"
[ "$reviews" -eq 0 ] || fail "the job was processed while the worker was stopped"

echo "== docker compose down, then up =="
down_and_up

echo "== the jobs, dedupe keys and dead letter are still there =="
[ "$(redis XRANGE reviews:jobs - +)" = "$jobs_before" ] || fail "the job stream changed across down and up"
[ "$(redis XRANGE reviews:dead - +)" = "$dead_before" ] || fail "reviews:dead changed across down and up"
expect_ttl "$pending_id"
expect_ttl "$queued_id"
send "$pending_id" 200 duplicate
send "$queued_id" 200 duplicate
echo "ok"

echo "== the queued job is processed =="
wait_until 60 "the review of $queued_id" reviewed "$queued_id"
echo "ok"

echo "== the job that was pending is redelivered (after 60s idle) =="
wait_until 120 "the review of $pending_id" reviewed "$pending_id"
[ "$(attempt "$pending_id")" = 2 ] || fail "expected the pending job to complete on attempt 2"
wait_until 15 "nothing to stay pending" nothing_pending
echo "ok"

# Long enough for a second review, had there been one.
sleep 3
for id in "$pending_id" "$queued_id"; do
  count_reviews "$id"
  [ "$reviews" -eq 1 ] || fail "expected one review for $id, found $reviews"
done
[ "$(attempt "$queued_id")" = 1 ] || fail "expected the queued job to complete on attempt 1"
echo "ok: each job was processed once"

echo "== the records survive docker compose down, then up =="
wait_until 30 "the record of $queued_id" recorded "$queued_id"
wait_until 30 "the record of $pending_id" recorded "$pending_id"
# The stub reviewer finds nothing, so a row per review is added by hand to see
# that findings are kept too.
sql "INSERT INTO findings (review_id, position, file, line, severity, comment)
     SELECT id, 0, 'durability-test.py', 1, 'info', 'durability test finding'
     FROM reviews" >/dev/null || fail "could not add test findings"
[ "$(sql 'SELECT count(*) FROM findings')" = 2 ] || fail "expected two findings"
records_before=$(records)
down_and_up
[ "$(records)" = "$records_before" ] || fail "the records changed across down and up"
echo "ok"

echo "== docker compose kill redis, right after a job is queued =="
stop_worker
send "$killed_id" 202 queued
compose kill redis >/dev/null 2>&1 || fail "docker compose kill redis failed"
jobs_ids="$pending_id $queued_id $killed_id"
up
jobs_after=$(redis XRANGE reviews:jobs - +)
for id in $jobs_ids; do
  [[ $jobs_after == *"$id"* ]] || fail "the job $id was lost when redis was killed"
  expect_ttl "$id"
done
[ "$(redis XRANGE reviews:dead - +)" = "$dead_before" ] || fail "reviews:dead changed when redis was killed"
send "$killed_id" 200 duplicate
wait_until 60 "the review of $killed_id" reviewed "$killed_id"
wait_until 15 "nothing to stay pending" nothing_pending
sleep 3
count_reviews "$killed_id"
[ "$reviews" -eq 1 ] || fail "expected one review for $killed_id, found $reviews"
# The worker container is new since these two were reviewed, and has only been
# restarted since, so its log holds any second review.
for id in "$pending_id" "$queued_id"; do
  count_reviews "$id"
  [ "$reviews" -eq 0 ] || fail "$id was processed again"
done
[ "$(redis XLEN reviews:jobs)" = 3 ] || fail "expected exactly three jobs"
echo "ok"

echo "== docker compose kill postgres, right after a job is recorded =="
saved_id=$run-saved
offline_id=$run-offline
after_id=$run-after
wait_until 30 "the record of $killed_id" recorded "$killed_id"
send "$saved_id" 202 queued
wait_until 60 "the record of $saved_id" recorded "$saved_id"
compose kill postgres >/dev/null 2>&1 || fail "docker compose kill postgres failed"
[ -z "$(compose ps -q --status running postgres)" ] || fail "postgres is still running"

echo "== a job is still processed while Postgres is down; its record is lost =="
send "$offline_id" 202 queued
wait_until 60 "the review of $offline_id" reviewed "$offline_id"
wait_until 15 "nothing to stay pending" nothing_pending
wait_until 30 "the warning that $offline_id was not recorded" not_written "$offline_id"
echo "ok"

up
records_after=$(records)
for id in "$pending_id" "$queued_id" "$killed_id" "$saved_id"; do
  recorded "$id" || fail "the record of $id was lost when postgres was killed"
done
# The rows stored before are there, unchanged.
while IFS= read -r line; do
  [[ $records_after == *"$line"* ]] || fail "a stored row changed when postgres was killed"
done <<<"$records_before"
[ "$(sql "SELECT count(*) FROM jobs")" = 4 ] || fail "expected exactly four recorded jobs"
# The running worker records again, without a restart.
send "$after_id" 202 queued
wait_until 60 "the record of $after_id" recorded "$after_id"
echo "ok"

# mount_of SERVICE: its mounts, as "type name destination;".
mount_of() {
  local id
  id=$(compose ps -q "$1" | tr -d '\r')
  docker inspect -f '{{range .Mounts}}{{.Type}} {{.Name}} {{.Destination}};{{end}}' "$id" | tr -d '\r'
}

echo "== persistence settings =="
[ "$(redis CONFIG GET appendonly | tail -n 1)" = yes ] || fail "appendonly is not on"
[ "$(redis CONFIG GET appendfsync | tail -n 1)" = everysec ] || fail "appendfsync is not everysec"
mounts=$(mount_of redis)
[ "$mounts" = "volume ${project}_redis-data /data;" ] || fail "redis mounts: $mounts"
[ "$(sql 'SHOW fsync')" = on ] || fail "fsync is not on"
[ "$(sql 'SHOW synchronous_commit')" = on ] || fail "synchronous_commit is not on"
mounts=$(mount_of postgres)
[ "$mounts" = "volume ${project}_postgres-data /var/lib/postgresql/data;" ] ||
  fail "postgres mounts: $mounts"
echo "ok"

echo "PASS: queued and pending jobs, dedupe keys and dead letters and records survived down/up, a killed redis and a killed postgres"
