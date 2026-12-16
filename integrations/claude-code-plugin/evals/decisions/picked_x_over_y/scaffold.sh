#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# The file the case's prompt names.
mkdir -p src/uploads
cat >src/uploads/retry.py <<'PY'
import time

RETRY_DELAY_S = 5


def upload_with_retries(send, attempts: int = 4):
    for attempt in range(attempts):
        try:
            return send()
        except ConnectionError:
            if attempt == attempts - 1:
                raise
            time.sleep(RETRY_DELAY_S)
PY

# A checkout of acme/uploads on a feature branch, as in a session that opens a PR.
if [[ ! -d .git ]]; then
  git init -q -b main
  git config remote.origin.url https://github.com/acme/uploads.git
  git add -A
  git -c user.name=eval -c user.email=eval@example.com commit -q -m base
  git checkout -q -b feat/upload-backoff
fi
