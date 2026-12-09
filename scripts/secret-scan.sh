#!/usr/bin/env bash
# Minimal pre-push secret scan. Uses gitleaks when available, else a grep fallback.
# The fallback scans the worktree *and* untracked files (git grep --untracked), so a
# leak is caught before `git add`, not only after the commit.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
if command -v gitleaks >/dev/null 2>&1; then
  exec gitleaks detect --no-banner --redact -v
fi
pattern='(Bearer [A-Za-z0-9._-]{20,}'
pattern+='|MISTRAL_API_KEY=[^[:space:]]+'
pattern+='|"(access|refresh|id)_token"[[:space:]]*:[[:space:]]*"[A-Za-z0-9._-]{16,}"'
pattern+='|(^|[^A-Za-z0-9])(sk|rk)-[A-Za-z0-9_-]{20,}'
pattern+='|gh[pousr]_[A-Za-z0-9]{20,}'
pattern+='|xox[baprs]-[A-Za-z0-9-]{10,}'
pattern+='|AIza[0-9A-Za-z_-]{30,}'
pattern+='|eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.'
pattern+='|-----BEGIN [A-Z ]*PRIVATE KEY-----)'
if git grep -nIE --untracked "$pattern" -- . ':!scripts/secret-scan.sh'; then
  echo "secret-scan: possible secret found" >&2; exit 1
fi
echo "secret-scan: clean (grep fallback)"
