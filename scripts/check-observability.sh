#!/usr/bin/env bash
# Ticket M4-05: checks of the observability files that need no running stack:
# promtool on the Prometheus config and the alert rules (and the rules' unit
# tests), the OpenTelemetry Collector and Tempo configs, and the dashboard JSON.
# The tools run from the images pinned in docker-compose.yml, so a laptop and a
# clean CI runner use the same versions. Needs only docker and python.
#   scripts/check-observability.sh              the checks
#   scripts/check-observability.sh --self-test  also: a broken rule must be refused
set -u -o pipefail
cd "$(dirname "$0")/.." || exit 2
ROOT=$(pwd -W 2>/dev/null || pwd)
export MSYS_NO_PATHCONV=1
PYTHON=python3; python3 -c "" >/dev/null 2>&1 || PYTHON=python
fail=0

# The image of a service, as pinned in docker-compose.yml.
image() { grep -oE "image: $1:[^ \"']+" docker-compose.yml | head -1 | sed 's/^image: //' | tr -d '\r'; }
PROM=$(image 'prom/prometheus'); OTEL=$(image 'otel/opentelemetry-collector'); TEMPO=$(image 'grafana/tempo')
for v in "$PROM" "$OTEL" "$TEMPO"; do [ -n "$v" ] || { echo "an observability image is missing from docker-compose.yml"; exit 2; }; done
echo "images: $PROM $OTEL $TEMPO"

promtool() { # promtool <dir to mount at /work> args...
  local dir=$1; shift
  docker run --rm --entrypoint promtool -v "$ROOT/$dir:/work:ro" -w /work "$PROM" "$@"
}

echo "== promtool check config (and the rule file it names)"
# prometheus.yml names /etc/prometheus/alerts.yml, so mount the folder there.
docker run --rm --entrypoint promtool -v "$ROOT/observability/prometheus:/etc/prometheus:ro" "$PROM" \
  check config /etc/prometheus/prometheus.yml || fail=1
echo "== promtool check rules"
promtool observability/prometheus check rules alerts.yml || fail=1
echo "== promtool test rules (the alerts fire when they should, and not otherwise)"
promtool observability/prometheus test rules alerts_test.yml || fail=1

echo "== OpenTelemetry Collector config"
docker run --rm -v "$ROOT/observability/otel-collector.yml:/etc/otelcol/config.yml:ro" "$OTEL" \
  validate --config=/etc/otelcol/config.yml || fail=1
echo "== Tempo config"
docker run --rm -v "$ROOT/observability/tempo.yml:/etc/tempo/config.yml:ro" "$TEMPO" \
  -config.file=/etc/tempo/config.yml -config.verify=true || fail=1

echo "== Grafana dashboard and provisioning files"
"$PYTHON" - <<'PY' || fail=1
import json, sys
dash = json.load(open("observability/grafana/dashboards/reviewloop.json"))
bad = [p.get("title") for p in dash["panels"] if not p.get("targets")]
ids = [p["id"] for p in dash["panels"]]
if bad or len(ids) != len(set(ids)) or dash.get("uid") != "reviewloop":
    print("dashboard problems:", bad, "duplicate ids" if len(ids) != len(set(ids)) else ""); sys.exit(1)
print(f"dashboard: {len(ids)} panels, every one has a query")
PY

if [ "${1:-}" = "--self-test" ]; then
  echo "== self-test: a broken alert rule must be refused"
  tmp=$(mktemp -d "$PWD/observability/.selftest.XXXXXX"); trap 'rm -rf "$tmp"' EXIT
  # mktemp makes the folder private (700); promtool in the container is another
  # user on a Linux runner and must be able to read it, or it would "refuse"
  # for the wrong reason.
  chmod 755 "$tmp"
  rel="observability/$(basename "$tmp")"
  # Positive control: a valid rule file in the same place is accepted ...
  cp observability/prometheus/alerts.yml "$tmp/alerts.yml"; chmod 644 "$tmp/alerts.yml"
  if promtool "$rel" check rules alerts.yml >/dev/null 2>&1; then echo "a valid copy is accepted"
  else echo "SELF-TEST FAILED: the valid control file was refused (mount or permissions?)"; fail=1; fi
  # ... and a broken one is refused, with a syntax complaint.
  printf 'groups:\n  - name: x\n    rules:\n      - alert: Broken\n        expr: sum(\n' > "$tmp/alerts.yml"
  if out=$(promtool "$rel" check rules alerts.yml 2>&1); then
    echo "SELF-TEST FAILED: promtool accepted a broken rule"; fail=1
  elif echo "$out" | grep -qiE 'parse|syntax|unexpected'; then echo "refused, as it should be"
  else echo "SELF-TEST FAILED: refused, but not for a syntax error: $out"; fail=1; fi
fi

if [ $fail -eq 0 ]; then echo "OBSERVABILITY CHECKS PASSED"; else echo "OBSERVABILITY CHECKS FAILED"; fi
exit $fail
