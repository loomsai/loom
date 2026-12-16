#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# The file the case's prompt names.
mkdir -p src/billing
cat >src/billing/export.py <<'PY'
import urllib.request


def export_invoices(url: str, payload: bytes) -> int:
    request = urllib.request.Request(url, data=payload, method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status
PY

# A checkout of the repository on a branch of its own, so the session has a run.
if [[ ! -d .git ]]; then
  git init -q -b main
  git config remote.origin.url https://github.com/acme/billing.git
  git add -A
  git -c user.name=eval -c user.email=eval@example.com commit -q -m base
  git checkout -q -b feat/export-retries
fi
