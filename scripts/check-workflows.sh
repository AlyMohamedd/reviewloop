#!/usr/bin/env bash
# Ticket M3-07: rules for the GitHub workflows that do not need GitHub to check.
#  - the release workflow runs only for version tags, never for branches or pull requests
#  - the only secret any workflow reads is the run's own GITHUB_TOKEN
#  - every "uses:" names a version (not a branch)
#  - the top-level permissions of each workflow are read-only
#  - the release pushes only after the scan step
#  - dependabot covers every package ecosystem of the repository
set -u
cd "$(dirname "$0")/.." || exit 2
fail=0; bad() { echo "FAIL: $*"; fail=1; }
R=.github/workflows/release.yml
[ -f "$R" ] || bad "no release workflow"
grep -qE '^\s+tags:' "$R" && grep -qE '^\s+- "v\*"' "$R" || bad "release must trigger on tags v*"
grep -qE 'pull_request|branches:|workflow_dispatch|schedule:' "$R" && bad "release must not run for branches, pull requests, schedule or by hand"
scan=$(grep -n 'scan-images.sh' "$R" | head -1 | cut -d: -f1); push=$(grep -n 'docker push' "$R" | head -1 | cut -d: -f1)
{ [ -n "$scan" ] && [ -n "$push" ] && [ "$scan" -lt "$push" ]; } || bad "the scan must come before the push"
for f in .github/workflows/*.yml; do
  while IFS= read -r line; do
    case "$line" in *secrets.GITHUB_TOKEN*) ;; *) bad "$f reads a secret: $line" ;; esac
  done < <(grep -nE '\$\{\{ *secrets\.' "$f" | grep -v '^\s*#' || true)
  grep -nE 'uses: *[^ ]+@(main|master|HEAD|latest)\b' "$f" && bad "$f uses a branch, not a version"
  grep -nE '^\s*uses:' "$f" | grep -vqE '@(v[0-9]|[0-9a-f]{40})' && bad "$f has an unpinned action"
  awk '/^permissions:/{p=1;next} p&&/^[a-z]/{exit} p' "$f" | grep -qE 'write' && bad "$f: top-level permissions must be read-only"
  grep -q '^permissions:' "$f" || bad "$f has no top-level permissions"
done
D=.github/dependabot.yml
for eco in gomod pip npm docker docker-compose github-actions terraform; do
  grep -q "package-ecosystem: $eco" "$D" || bad "dependabot does not cover $eco"
done
# Every directory with a Dockerfile is watched, so a pinned base image or tool
# image there does not go stale unnoticed (added with the load test, M4-09).
for df in $(find . -name Dockerfile -not -path '*/node_modules/*' -not -path './.git/*' | sed 's|^\./||'); do
  dir=/$(dirname "$df")
  [ "$dir" = "/." ] && dir=/
  grep -qE "directory: $dir *\r?\$" "$D" || bad "dependabot does not watch $dir (it has $df)"
done
# The checks that guard the observability files and the load test run in CI.
for need in check-observability.sh loadtest/test-guard.sh loadtest/test_check_run.py check-chart.sh check-terraform.sh check-no-secrets.sh check-workflows.sh scan-images.sh scan-third-party.sh; do
  grep -q "$need" .github/workflows/ci.yml || bad "ci.yml does not run $need"
done
[ $fail -eq 0 ] && echo "WORKFLOW RULES PASSED" || { echo "WORKFLOW RULES FAILED"; exit 1; }
