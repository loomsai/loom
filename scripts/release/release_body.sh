#!/usr/bin/env bash
# Writes the GitHub Release body for the tag GITHUB_REF_NAME to OUT: the reviewed
# notes in NOTES (an empty file for a candidate without them), then the notes
# GitHub generates from the commits since PREVIOUS_TAG. GitHub refuses a body
# over 125,000 characters, so past that the generated list gives way to its
# compare link. Needs gh signed in with contents: write.
#
# Usage: release_body.sh NOTES OUT
set -euo pipefail

notes=$1 out=$2
args=(-f tag_name="$GITHUB_REF_NAME")
if [ -n "${PREVIOUS_TAG:-}" ]; then args+=(-f previous_tag_name="$PREVIOUS_TAG"); fi
generated=$(gh api -X POST "repos/$GITHUB_REPOSITORY/releases/generate-notes" "${args[@]}" --jq .body)
compose() {
  if [ -s "$notes" ]; then
    cat "$notes"
    echo
  fi
  printf '%s\n' "$1"
}
compose "$generated" >"$out"
# A character is at least one byte, so a byte count within the limit is too.
if [ "$(wc -c <"$out")" -gt 125000 ]; then
  compose "$(grep -m1 '^\*\*Full Changelog\*\*' <<<"$generated" || true)" >"$out"
fi
