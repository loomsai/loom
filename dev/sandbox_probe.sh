#!/usr/bin/env bash
# Can a freshly started colour use the git mirrors and repository-job sandbox?
# redeploy.sh checks both after readiness and before moving the proxy.
#
# Each container started under the loom-repo-sandbox profile (decided from what
# it runs with, not the compose text) must pass sandbox_available(); one that
# does not run under it is skipped. A container that cannot be inspected or
# fails a check stops the deploy. Remove the staged containers so a rollback
# cannot select a colour that failed a check.
#
# Usage: dev/sandbox_probe.sh <colour>
# Exit:  0 go · 1 stop (the colour's containers removed)

set -euo pipefail

colour=${1:?usage: dev/sandbox_probe.sh <colour>}
containers=("loom-$colour" "loom-$colour-workers")

stop() {
  echo "!!! $1; not swapping."
  echo "    Removing the staged loom-$colour containers. See docs/operations/code-index-operations.md."
  docker rm -f -v "${containers[@]}" >/dev/null || true
  exit 1
}

for c in "${containers[@]}"; do
  opts=$(docker inspect -f '{{.HostConfig.SecurityOpt}}' "$c") || stop "cannot inspect $c"
  docker exec "$c" sh -c 'test -d "$1" && test -r "$1" && test -w "$1" && test -x "$1"' \
    sh /app/var/code_repos || stop "$c cannot read and write /app/var/code_repos"
  # The whole token: `[seccomp=… apparmor=loom-repo-sandbox systempaths=…]`.
  if [[ " ${opts//[\[\]]/ } " != *" apparmor=loom-repo-sandbox "* ]]; then
    continue
  fi
  # sandbox.py logs why a probe fails at WARNING, which shows here.
  docker exec "$c" python -c \
    'from server.code.app.index import sandbox as s; raise SystemExit(0 if s.sandbox_available() else 1)' \
    || stop "$c cannot run the repository-job sandbox (the warning above says why)"
done
