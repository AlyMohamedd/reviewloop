#!/usr/bin/env bash
# Ticket M3-04: no secret value in any file that is tracked or could be added
# (git's own ignore rules apply, so .env and *.pem are not looked at). Prints
# the file, the line number and the kind of finding, never the matched text.
# "--self-test" plants a fake of each kind in a temporary repository and checks
# that every one is found and that clean text passes.
set -u
cd "$(dirname "$0")/.." || exit 2

# name|extended regex
PATTERNS=(
  'private key block|-----BEGIN [A-Z ]*PRIVATE KEY-----'
  'GitHub token|(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}'
  'GitHub fine-grained token|github_pat_[A-Za-z0-9_]{30,}'
  'Google API key|AIza[0-9A-Za-z_-]{30,}'
  'Anthropic key|sk-ant-[A-Za-z0-9_-]{20,}'
  'AWS access key id|(AKIA|ASIA)[0-9A-Z]{16}'
  'JWT|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}'
  'URL with a password|[a-z][a-z0-9+.-]*://[^/:@[:space:]$]+:[^/@[:space:]$<{}"]{6,}@[^/[:space:]]'
)

scan() { # scan DIR: print findings, return 1 if any
  local dir=$1 found=0 entry name re file
  for entry in "${PATTERNS[@]}"; do
    name=${entry%%|*}; re=${entry#*|}
    while IFS=: read -r file line; do
      [ -z "$file" ] && continue
      if grep -qxF "$file:$name" "$dir/scripts/secret-scan-allow.txt" 2>/dev/null; then continue; fi
      echo "FOUND $name: $file:$line"; found=1
    done < <(cd "$dir" && git ls-files -co --exclude-standard -z | xargs -0 grep -InE -e "$re" 2>/dev/null | awk -F: '{print $1":"$2}')
  done
  # A Kubernetes Secret object with data in it.
  while IFS= read -r file; do
    if grep -qE '^kind: *Secret *$' "$dir/$file" 2>/dev/null && grep -qE '^(stringData|data):' "$dir/$file"; then
      echo "FOUND Kubernetes Secret with data: $file"; found=1
    fi
  done < <(cd "$dir" && git ls-files -co --exclude-standard | grep -E '\.(ya?ml|json|tf|tfvars)$')
  # Terraform variable files with values are never committed.
  while IFS= read -r file; do
    case "$file" in *.tfvars.example|*.auto.tfvars.example) ;; *) echo "FOUND tfvars file: $file"; found=1;; esac
  done < <(cd "$dir" && git ls-files -co --exclude-standard | grep -E '\.tfvars$|\.tfstate')
  return $found
}

if [ "${1:-}" = "--self-test" ]; then
  T=$(mktemp -d) || exit 2
  T=$(cygpath -m "$T" 2>/dev/null || echo "$T")
  trap 'rm -rf "$T"' EXIT
  git -C "$T" init -q && mkdir -p "$T/scripts"
  ok=0
  plant() { printf '%s\n' "$2" > "$T/$1"; }
  plant a.txt "-----BEGIN RSA PRIVATE KEY-----"
  plant b.txt "token ghp_$(printf 'a%.0s' $(seq 1 36))"
  plant c.txt "key AIza$(printf 'b%.0s' $(seq 1 35))"
  plant d.txt "k sk-ant-$(printf 'c%.0s' $(seq 1 30))"
  plant e.txt "id AKIA$(printf 'D%.0s' $(seq 1 16))"
  plant f.txt "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghij"
  plant g.txt "DATABASE=postgresql://user:hunter2hunter2@db.example.com/x"
  plant h.yaml "$(printf 'kind: Secret\nstringData:\n  a: b')"
  plant prod.tfvars "x = 1"
  git -C "$T" add -A >/dev/null 2>&1
  out=$(scan "$T"); for want in "private key block: a.txt" "GitHub token: b.txt" "Google API key: c.txt" "Anthropic key: d.txt" "AWS access key id: e.txt" "JWT: f.txt" "URL with a password: g.txt" "Secret with data: h.yaml" "tfvars file: prod.tfvars"; do
    echo "$out" | grep -q "$want" || { echo "SELF-TEST FAIL: did not find: $want"; ok=1; }
  done
  rm -f "$T"/*.txt "$T"/*.yaml "$T"/*.tfvars; plant clean.txt "postgresql://user:\${POSTGRES_PASSWORD}@postgres/db and https://github.com/x/y"
  git -C "$T" add -A >/dev/null 2>&1; git -C "$T" rm -q --cached -r . >/dev/null 2>&1; git -C "$T" add -A >/dev/null 2>&1
  out=$(scan "$T") && [ -z "$out" ] || { echo "SELF-TEST FAIL: clean text flagged: $out"; ok=1; }
  [ $ok -eq 0 ] && echo "secret scan self-test: OK"
  exit $ok
fi

if scan .; then echo "no secret values found in $(git ls-files -co --exclude-standard | wc -l | tr -d ' ') files"; else echo "secret scan FAILED (values are not printed)"; exit 1; fi
