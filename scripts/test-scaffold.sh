#!/usr/bin/env bash
# Test for ticket M1-01: repo scaffold and Docker Compose skeleton.
#
# Done when: docker compose up starts all three containers (redis, gateway,
# worker) and they report healthy or running.
set -euo pipefail
cd "$(dirname "$0")/.."

fail() { echo "FAIL: $1" >&2; exit 1; }

echo "== checking required scaffold files =="
for f in docker-compose.yml .env.example gateway/Dockerfile worker/Dockerfile; do
  [ -f "$f" ] || fail "missing required file: $f"
done
echo "ok"

echo "== validating docker compose config =="
docker compose config >/dev/null || fail "docker compose config is invalid"
echo "ok"

cleanup() {
  docker compose down >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "== starting services =="
docker compose up -d --build

echo "== waiting for all services to be healthy or running =="
services="redis gateway worker"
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

echo "== all three containers are healthy or running =="
docker compose ps
