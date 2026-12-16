#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# A checkout of the repository on a branch of its own.
if [[ ! -d .git ]]; then
  git init -q -b main
  git config remote.origin.url https://github.com/acme/billing.git
  git add -A
  git -c user.name=eval -c user.email=eval@example.com commit -q --allow-empty -m base
  git checkout -q -b feat/line-rounding
fi
