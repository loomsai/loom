#!/bin/sh
# Prints `gates_release=true` when this docker-smoke run gates a release (a weekly or
# dispatched run, a pull request into a release/X.Y line or a push there, and a pull request
# or pushed commit titled `Release X.Y.Z`, with or without ` (#N)`: the release pull request
# and its merge commit), else `gates_release=false`. Such a run builds both images without
# the cache and fails on a scan finding, as the release's own scan does, since a pushed
# vX.Y.Z tag is never moved.
#
#   EVENT=push REF=refs/heads/main TITLE="Release 1.5.0 (#2100)" sh scripts/gates/docker_smoke_gate.sh
set -eu

gates_release=false
case "${EVENT:-}" in schedule | workflow_dispatch) gates_release=true ;; esac
case "${REF:-}" in refs/heads/release/*) gates_release=true ;; esac
case "${BASE:-}" in release/*) gates_release=true ;; esac
# A pull request's title, or a pushed commit's subject: its message's first line.
subject=$(printf '%s\n' "${TITLE:-}" | head -n 1)
if printf '%s\n' "$subject" | grep -Eq '^Release [0-9]+\.[0-9]+\.[0-9]+( \(#[0-9]+\))?$'; then
  gates_release=true
fi
echo "gates_release=$gates_release"
