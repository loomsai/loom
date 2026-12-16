#!/usr/bin/env bash
# Writes the reviewed release notes of vFINAL to OUT: the section of the merged
# pull request titled exactly "Release FINAL", whose merge commit is in HEAD's
# history, from the line "## Release notes for vFINAL" to the line
# "<!-- end release notes -->" (prepare.py writes it), so no template text
# after the section reaches the release. A title can be edited after merge, so
# only a pull request from a branch of this repository counts, which needs write
# access, and two such pull requests count as none. Without them a final fails and a
# candidate (PRERELEASE true) warns. Needs gh signed in and the history fetched.
#
# Usage: reviewed_notes.sh FINAL PRERELEASE OUT
set -euo pipefail

final=$1 prerelease=$2 out=$3
title="Release $final"
: >"$out"
pull=$(gh pr list --repo "$GITHUB_REPOSITORY" --state merged \
  --search "\"$title\" in:title" --json title,body,mergeCommit,isCrossRepository \
  --jq "map(select(.title == \"$title\" and (.isCrossRepository | not))) | if length == 1 then .[0] else empty end")
if [ -n "$pull" ] && git merge-base --is-ancestor "$(jq -r '.mergeCommit.oid' <<<"$pull")" HEAD; then
  # A file, not a pipe: awk stops at the marker, and a writer still sending would fail.
  body=$(mktemp)
  jq -r '.body // ""' <<<"$pull" >"$body"
  awk -v heading="## Release notes for v$final" -v end="<!-- end release notes -->" '
    { sub(/\r$/, "") }
    $0 == heading { found = 1; next }
    found && $0 == end { ended = 1; exit }
    found { text = text $0 "\n" }
    END { if (ended) printf "%s", text }
  ' "$body" >"$out"
  rm -f "$body"
fi
if [ ! -s "$out" ]; then
  missing="No reviewed release notes for v$final: the merged pull request titled \"$title\" needs a \"## Release notes for v$final\" section ending at \"<!-- end release notes -->\". GitHub's search can take a minute to list a pull request just merged: if it has the section, re-run the failed jobs"
  if [ "$prerelease" = true ]; then
    echo "::warning::$missing"
  else
    echo "::error::$missing"
    exit 1
  fi
fi
