#!/usr/bin/env bash
# Ticket M4-08: the load test refuses every target but http://127.0.0.1:<port>.
# Needs python only; nothing is sent anywhere. Also checks the refusal in run.sh
# and in the k6 script's own guard.
set -u
cd "$(dirname "$0")/../.."
PYTHON=python3; python3 -c "" >/dev/null 2>&1 || PYTHON=python
fail=0
accept() { out=$("$PYTHON" scripts/loadtest/guard.py "$1" 2>/dev/null) && [ "$out" = "$2" ] && echo "ok: accepted $1" || { echo "FAIL: $1 should be accepted as port $2"; fail=1; }; }
refuse() { if "$PYTHON" scripts/loadtest/guard.py "$1" >/dev/null 2>&1; then echo "FAIL: $1 was accepted"; fail=1; else echo "ok: refused $1"; fi; }
accept http://127.0.0.1:8080 8080
accept http://127.0.0.1:8080/ 8080
accept http://127.0.0.1:9 9
for url in "" "http://localhost:8080" "http://127.0.0.2:8080" "http://127.0.0.1" "https://127.0.0.1:8080" \
  "http://127.0.0.1:8080/webhooks/github" "http://127.0.0.1:8080?x=1" "http://127.0.0.1@evil.example:8080" \
  "http://user@127.0.0.1:8080" "http://127.0.0.1.evil.example:8080" "http://evil.example:8080" \
  "http://example.com" "http://10.0.0.5:8080" "http://[::1]:8080" "http://0.0.0.0:8080" "http://127.1:8080" \
  "http://2130706433:8080" "http://127.0.0.1:0" "http://127.0.0.1:70000" "http://127.0.0.1:8080#x" \
  " http://evil.example:80" "http://127.0.0.1:8080 http://evil.example"; do refuse "$url"; done
# run.sh stops at the guard, before it looks at Docker.
for url in "http://example.com" "http://localhost:8080" "http://10.1.2.3:8080"; do
  if TARGET=$url bash scripts/loadtest/run.sh smoke >/dev/null 2>&1; then echo "FAIL: run.sh accepted $url"; fail=1
  else code=$(TARGET=$url bash scripts/loadtest/run.sh smoke >/dev/null 2>&1; echo $?); [ "$code" = 2 ] && echo "ok: run.sh refused $url (exit 2)" || { echo "FAIL: run.sh exit $code for $url, want 2"; fail=1; }; fi
done
# The k6 script refuses on its own too (init code throws before any request).
K6=$(sed -n 's/^FROM //p' scripts/loadtest/Dockerfile | head -1 | tr -d '\r')
if command -v docker >/dev/null; then
  ROOT=$(pwd -W 2>/dev/null || pwd); export MSYS_NO_PATHCONV=1
  k6inspect() { docker run --rm -v "$ROOT/scripts:/scripts:ro" "$K6" inspect -e TARGET="$1" -e WEBHOOK_SECRET=x /scripts/loadtest/webhook.js 2>&1; }
  for url in "http://example.com:8080" "http://10.0.0.5:8080" "http://localhost:8080" "http://127.0.0.1.evil.example:8080"; do
    # Refused for the right reason: the script says so, not some other error.
    if k6inspect "$url" | grep -q "refused: the load test may only target this machine"; then
      echo "ok: the k6 script refused $url"; else echo "FAIL: the k6 script did not refuse $url"; fail=1; fi
  done
  for url in "http://127.0.0.1:8080" "http://host.docker.internal:8080"; do
    if k6inspect "$url" | grep -q '"scenarios"'; then echo "ok: k6 inspect passes for $url"; else echo "FAIL: k6 inspect failed for $url"; fail=1; fi
  done
fi
[ $fail -eq 0 ] && echo "LOADTEST GUARD TESTS PASSED" || { echo "LOADTEST GUARD TESTS FAILED"; exit 1; }
