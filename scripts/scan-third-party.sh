#!/usr/bin/env bash
# Ticket M4-09: scan the third-party images of the observability profile and of the
# load test with Trivy (Docker image aquasec/trivy). These images are built by their
# vendors, run on a developer machine only (loopback), and are not part of what ships
# to a cluster. The rule differs from scripts/scan-images.sh for that reason:
#   - a CRITICAL finding that has a fix FAILS the run (the vendor must ship a fix, or
#     the image must be replaced or bumped);
#   - HIGH findings that have a fix are COUNTED and printed, but do not fail: the newest
#     tags of Prometheus, Tempo and k6 still carry some in their Go dependencies, which
#     only the vendor can update (measured when this script was written, see
#     docs/PROGRESS.md, M4-09). Dependabot proposes the image bumps weekly.
# Images come from docker-compose.yml (prometheus, otel-collector, tempo, grafana) and
# from scripts/loadtest/Dockerfile (k6), so a bump is scanned without touching this file.
#   TRIVY_CACHE_DIR   host folder for the vulnerability database (default ~/.cache/trivy)
#   TRIVY_IMAGE       default aquasec/trivy:0.77.0
set -u -o pipefail
cd "$(dirname "$0")/.." || exit 2
export MSYS_NO_PATHCONV=1
CACHE=${TRIVY_CACHE_DIR:-$HOME/.cache/trivy}; mkdir -p "$CACHE"
CACHEW=$(cygpath -m "$CACHE" 2>/dev/null || echo "$CACHE")
TRIVY=${TRIVY_IMAGE:-aquasec/trivy:0.77.0}
OUT=$(mktemp -d "$PWD/.scan3.XXXXXX"); trap 'rm -rf "$OUT"' EXIT
chmod 755 "$OUT"
OUTNAME=$(basename "$OUT")
OUTW=$(cygpath -m "$OUT" 2>/dev/null || echo "$OUT") # docker.exe wants a Windows path
ROOT=$(pwd -W 2>/dev/null || pwd)
fail=0

images=()
for name in prom/prometheus otel/opentelemetry-collector grafana/tempo grafana/grafana; do
  img=$(grep -oE "image: $name:[^ \"']+" docker-compose.yml | head -1 | sed 's/^image: //' | tr -d '\r')
  [ -n "$img" ] || { echo "no $name image in docker-compose.yml"; exit 2; }
  images+=("$img")
done
k6=$(sed -n 's/^FROM //p' scripts/loadtest/Dockerfile | head -1 | tr -d '\r')
[ -n "$k6" ] || { echo "no k6 image in scripts/loadtest/Dockerfile"; exit 2; }
images+=("$k6")

# A big image (Grafana) takes more than Trivy's default 5 minutes on a slow disk.
trivy() { docker run --rm -v "$ROOT/$OUTNAME:/img:ro" -v "$CACHEW:/root/.cache/trivy" "$TRIVY" image --no-progress --quiet --scanners vuln --ignore-unfixed --timeout 30m "$@"; }
for img in "${images[@]}"; do
  n=$(echo "$img" | tr '/:' '__')
  echo "== $img"
  docker pull -q "$img" >/dev/null || { echo "could not pull $img"; fail=1; continue; }
  docker save -o "$OUTW/$n.tar" "$img" || { fail=1; continue; }
  chmod 644 "$OUT/$n.tar"
  trivy --severity CRITICAL --exit-code 1 --input "/img/$n.tar" || { echo "CRITICAL findings with a fix in $img, or the scan itself failed (see above)"; fail=1; }
  high=$(trivy --severity HIGH --exit-code 0 --format json --input "/img/$n.tar" | \
    python3 -c 'import sys,json; d=json.load(sys.stdin); print(sum(len(r.get("Vulnerabilities") or []) for r in d.get("Results") or []))' 2>/dev/null || \
    trivy --severity HIGH --exit-code 0 --format json --input "/img/$n.tar" | python -c 'import sys,json; d=json.load(sys.stdin); print(sum(len(r.get("Vulnerabilities") or []) for r in d.get("Results") or []))')
  echo "   HIGH entries with a fix (reported, not failing; one flaw in two binaries counts twice): $high"
  rm -f "$OUT/$n.tar"
done
[ $fail -eq 0 ] && echo "THIRD-PARTY SCAN PASSED (no CRITICAL finding with a fix)" || { echo "THIRD-PARTY SCAN FOUND PROBLEMS"; exit 1; }
