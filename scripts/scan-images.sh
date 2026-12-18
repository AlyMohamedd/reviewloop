#!/usr/bin/env bash
# Ticket M3-06: build the three images and scan them, and the dependency files,
# with Trivy (Docker image aquasec/trivy). Fails on a HIGH or CRITICAL finding
# that has a fix. Nothing is pushed anywhere.
#   TRIVY_CACHE_DIR   host folder for the vulnerability database (default ~/.cache/trivy)
#   TRIVY_IMAGE       default aquasec/trivy:0.77.0
#   SCAN_TAG          image tag to build and scan, default rl-scan
set -u -o pipefail
cd "$(dirname "$0")/.." || exit 2
export MSYS_NO_PATHCONV=1
ROOT=$(pwd -W 2>/dev/null || pwd)
CACHE=${TRIVY_CACHE_DIR:-$HOME/.cache/trivy}; mkdir -p "$CACHE"
CACHEW=$(cygpath -m "$CACHE" 2>/dev/null || echo "$CACHE")
TRIVY=${TRIVY_IMAGE:-aquasec/trivy:0.77.0}
TAG=${SCAN_TAG:-rl-scan}
OUT=$(mktemp -d "$PWD/.scan.XXXXXX"); trap 'rm -rf "$OUT"' EXIT
OUTNAME=$(basename "$OUT")
OUTW=$(cygpath -m "$OUT" 2>/dev/null || echo "$OUT") # docker.exe wants a Windows path
fail=0
trivy() { docker run --rm -v "$ROOT:/src:ro" -v "$CACHEW:/root/.cache/trivy" "$@"; }
COMMON=(--no-progress --quiet --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1)

echo "== dependency files (Go, pip, npm)"
for f in gateway/go.mod worker/requirements.txt dashboard/package-lock.json; do
  trivy "$TRIVY" fs "${COMMON[@]}" --scanners vuln "/src/$f" || { echo "FINDINGS in $f"; fail=1; }
done

echo "== images"
for pair in gateway:gateway worker:worker dashboard:dashboard; do
  name=${pair%%:*}; dir=${pair##*:}
  docker build -q -t "reviewloop-$name:$TAG" "$dir" >/dev/null || { echo "build of $name failed"; fail=1; continue; }
  docker save -o "$OUTW/$name.tar" "reviewloop-$name:$TAG" || { fail=1; continue; }
  docker run --rm -v "$ROOT/$OUTNAME:/img:ro" -v "$CACHEW:/root/.cache/trivy" "$TRIVY" image "${COMMON[@]}" --scanners vuln --input "/img/$name.tar" \
    || { echo "FINDINGS in image $name"; fail=1; }
  docker rmi "reviewloop-$name:$TAG" >/dev/null 2>&1
done

[ $fail -eq 0 ] && echo "SCAN PASSED" || { echo "SCAN FOUND PROBLEMS"; exit 1; }
