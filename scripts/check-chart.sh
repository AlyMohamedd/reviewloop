#!/usr/bin/env bash
# Ticket M3-04: everything that can be checked about the Kubernetes chart without
# a cluster. Uses helm 3.16.2 and kubeconform from their Docker images (kubeconform
# from PATH if installed). Needs Go for the rules.
#   scripts/check-chart.sh            run all checks
#   scripts/check-chart.sh --update   also rewrite the golden render
#   scripts/check-chart.sh --self-test  plant bad values and check they are caught
set -u -o pipefail
cd "$(dirname "$0")/.." || exit 2
ROOT=$(pwd -W 2>/dev/null || pwd)
export MSYS_NO_PATHCONV=1
GOLDEN=gateway/internal/chartcheck/testdata/rendered-default.yaml
K8S=${KUBERNETES_VERSION:-1.31.0}
CHART=deploy/helm/reviewloop

# kubeconform is pinned the same way (the image tag below). The CRDs the chart can
# render (ServiceMonitor, ScaledObject) are checked against schemas kept in
# deploy/helm/schemas (from the datree CRDs catalog, MIT, see its README), so no
# check fetches anything from the network and none is skipped.
SCHEMAS='deploy/helm/schemas/{{ .ResourceKind }}_{{ .ResourceAPIVersion }}.json'

# helm is run from a pinned Docker image, never from PATH: the golden render is compared
# byte for byte, and different helm versions render differently (a runner's newer helm
# made the comparison fail in CI). HELM_FROM_PATH=1 uses the installed helm instead.
helm_() { if [ "${HELM_FROM_PATH:-}" = 1 ] && command -v helm >/dev/null; then helm "$@"; else docker run --rm -v "$ROOT:/w" -w /w alpine/helm:3.16.2 "$@"; fi; }
conform() { if command -v kubeconform >/dev/null; then kubeconform "$@"; else docker run --rm -v "$ROOT:/w" -w /w ghcr.io/yannh/kubeconform:v0.7.0 "$@"; fi; }
render() { helm_ template rl $CHART --namespace reviewloop "$@" | tr -d '\r'; }

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
# The rendered files must be where Docker (on Windows) can see them: keep them in the repository tree.
OUT=$(mktemp -d "$PWD/.chart-check.XXXXXX"); trap 'rm -rf "$TMP" "$OUT"' EXIT
OUTW=$(cygpath -m "$OUT" 2>/dev/null || echo "$OUT") # the form Go on Windows understands
fail=0
step() { echo "== $*"; }

if [ "${1:-}" = "--self-test" ]; then
  step "self-test: a chart that posts for real by default must be refused"
  render --set reviewDryRun=false > "$OUT/bad.yaml"
  if (cd gateway && RENDERED_CHART="$OUTW/bad.yaml" go test -count=1 ./internal/chartcheck -run FromEnvironment >/dev/null 2>&1); then
    echo "SELF-TEST FAIL: a chart with reviewDryRun=false was accepted"; exit 1
  else echo "refused, as it should be"; fi
  step "self-test: a secret planted in a file must be found"
  bash scripts/check-no-secrets.sh --self-test || exit 1
  exit 0
fi

step "helm lint (default and production-like values)"
helm_ lint $CHART || fail=1
helm_ lint $CHART --set worker.githubApp.enabled=true --set worker.githubApp.appId=12345 --set ingress.className=nginx >/dev/null || fail=1

step "helm template, default values, against the golden render"
render > "$OUT/default.yaml" || fail=1
if [ "${1:-}" = "--update" ]; then cp "$OUT/default.yaml" "$GOLDEN"; fi
if ! diff <(tr -d '\r' < "$GOLDEN") "$OUT/default.yaml" >/dev/null; then
  echo "the golden render is stale: run scripts/check-chart.sh --update and commit it"; fail=1
  diff <(tr -d '\r' < "$GOLDEN") "$OUT/default.yaml" | head -20
fi

step "helm template, production-like values"
render --set worker.githubApp.enabled=true --set worker.githubApp.appId=12345 --set reviewDryRun=false \
  --set images.registry=registry.example/reviewloop --set images.tag=v1.2.3 --set ingress.className=nginx \
  --set ingress.tlsSecretName=reviewloop-tls --set api.dashboardAllowedLogins=someone \
  --set metrics.serviceMonitor.enabled=true --set metrics.serviceMonitor.labels.release=prometheus \
  --set autoscaling.enabled=true --set autoscaling.maxReplicas=4 > "$OUT/prod.yaml" || fail=1
render --set networkPolicy.enabled=false --set ingress.enabled=false > "$OUT/minimal.yaml" || fail=1
if render --set worker.githubApp.enabled=true >/dev/null 2>&1; then echo "an enabled app without an appId must not render"; fail=1; fi
if render --set autoscaling.enabled=true --set autoscaling.minReplicas=0 >/dev/null 2>&1; then echo "autoscaling to zero must not render"; fail=1; fi
if render --set autoscaling.enabled=true --set autoscaling.minReplicas=3 --set autoscaling.maxReplicas=2 >/dev/null 2>&1; then echo "a maximum below the minimum must not render"; fail=1; fi

step "kubeconform (strict, Kubernetes $K8S)"
conform -strict -summary -kubernetes-version "$K8S" -schema-location default -schema-location "$SCHEMAS" "${OUT#$PWD/}/default.yaml" "${OUT#$PWD/}/prod.yaml" "${OUT#$PWD/}/minimal.yaml" || fail=1

step "chart rules (per-service variables, secrets, probes, limits, policies)"
(cd gateway && go test -count=1 ./internal/chartcheck) || fail=1
(cd gateway && RENDERED_CHART="$OUTW/prod.yaml" RENDERED_DEFAULTS=no go test -count=1 ./internal/chartcheck -run FromEnvironment) || fail=1

step "no secret value in any file"
bash scripts/check-no-secrets.sh || fail=1

[ $fail -eq 0 ] && echo "CHART CHECKS PASSED" || { echo "CHART CHECKS FAILED"; exit 1; }
