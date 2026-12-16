#!/usr/bin/env bash
# Test for ticket M1-01: repo scaffold and Docker Compose skeleton.
#
# Done when: docker compose up starts all three containers (redis, gateway,
# worker) and they report healthy or running.
#
# Also ticket H-01: the ports are published on 127.0.0.1 only, and Redis
# requires REDIS_PASSWORD. It uses the password from .env (or the shell); with
# no .env at all it makes up a throwaway one.
#
# Ticket M2-01: the same for Postgres and POSTGRES_PASSWORD.
set -euo pipefail
cd "$(dirname "$0")/.."

fail() { echo "FAIL: $1" >&2; exit 1; }

echo "== checking required scaffold files =="
for f in docker-compose.yml .env.example gateway/Dockerfile worker/Dockerfile dashboard/Dockerfile; do
  [ -f "$f" ] || fail "missing required file: $f"
done
echo "ok"

grep -q '^REDIS_PASSWORD=.' .env.example || fail ".env.example does not set REDIS_PASSWORD"

if [ ! -f .env ] && [ -z "${REDIS_PASSWORD:-}" ]; then
  export REDIS_PASSWORD=scaffold-test-password
fi

grep -q '^POSTGRES_PASSWORD=.' .env.example || fail ".env.example does not set POSTGRES_PASSWORD"
if [ ! -f .env ] && [ -z "${POSTGRES_PASSWORD:-}" ]; then
  export POSTGRES_PASSWORD=scaffold-test-password
fi

echo "== validating the compose file =="
# A dry run loads and interpolates the file, starts nothing and prints no value.
docker compose --dry-run up -d >/dev/null 2>&1 || fail "docker-compose.yml is invalid"
echo "ok"

echo "== an empty REDIS_PASSWORD is refused with a clear message =="
# A variable set in the shell, even to nothing, overrides .env.
if out=$(REDIS_PASSWORD= docker compose --dry-run up -d 2>&1 >/dev/null); then
  fail "docker compose accepted an empty REDIS_PASSWORD"
fi
[[ $out == *REDIS_PASSWORD* && $out == *README* ]] ||
  fail "the error does not say to set REDIS_PASSWORD (see README): $out"
echo "ok"

echo "== an empty POSTGRES_PASSWORD is refused with a clear message =="
if out=$(POSTGRES_PASSWORD= docker compose --dry-run up -d 2>&1 >/dev/null); then
  fail "docker compose accepted an empty POSTGRES_PASSWORD"
fi
[[ $out == *POSTGRES_PASSWORD* && $out == *README* ]] ||
  fail "the error does not say to set POSTGRES_PASSWORD (see README): $out"
echo "ok"

cleanup() {
  docker compose down >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "== starting services =="
docker compose up -d --build

echo "== waiting for all services to be healthy or running =="
services="redis postgres gateway worker api dashboard"
deadline=$((SECONDS + 60))
for svc in $services; do
  while true; do
    status=$(docker compose ps --format '{{.Service}} {{.State}} {{.Health}}' | awk -v s="$svc" '$1==s {print $2, $3}')
    state=$(echo "$status" | awk '{print $1}')
    health=$(echo "$status" | awk '{print $2}')

    if [ "$state" = "running" ] && { [ "$health" = "healthy" ] || [ -z "$health" ]; }; then
      echo "$svc: $state ${health:+($health)}"
      break
    fi

    if [ $SECONDS -ge $deadline ]; then
      docker compose ps
      fail "$svc did not become healthy or running within 60 seconds (state=$state health=$health)"
    fi
    sleep 1
  done
done

echo "== all containers are healthy or running =="
docker compose ps

echo "== ports are published on 127.0.0.1 only =="
for entry in redis:6379 postgres:5432 gateway:8080 api:8081 dashboard:3000; do
  svc=${entry%:*}
  port=${entry#*:}
  id=$(docker compose ps -q "$svc" | tr -d '\r')
  bound=$(docker inspect -f '{{range $p, $b := .NetworkSettings.Ports}}{{range $b}}{{.HostIp}}:{{.HostPort}}->{{$p}};{{end}}{{end}}' "$id" | tr -d '\r')
  [ "$bound" = "127.0.0.1:$port->$port/tcp;" ] || fail "$svc is published as: $bound"
  echo "$svc: $bound"
done

echo "== redis refuses commands without the password =="
reply=$(docker compose exec -T redis env -u REDISCLI_AUTH redis-cli ping 2>&1 | tr -d '\r')
[[ $reply == *NOAUTH* ]] || fail "unauthenticated PING was answered: $reply"
reply=$(docker compose exec -T redis env -u REDISCLI_AUTH redis-cli XLEN reviews:jobs 2>&1 | tr -d '\r')
[[ $reply == *NOAUTH* ]] || fail "unauthenticated XLEN was answered: $reply"
reply=$(docker compose exec -T redis redis-cli ping | tr -d '\r')
[ "$reply" = PONG ] || fail "authenticated PING failed: $reply"
echo "ok"

echo "== the gateway reaches redis with the password =="
deadline=$((SECONDS + 30))
until docker compose exec -T gateway wget -q -O - http://127.0.0.1:8080/readyz >/dev/null 2>&1; do
  [ $SECONDS -lt $deadline ] || fail "the gateway did not become ready"
  sleep 1
done
echo "ok"

echo "== all scaffold checks passed =="
