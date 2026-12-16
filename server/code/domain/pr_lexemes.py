"""PR-text lexemes and linked issues for `loom.code_pr_history`.

A merged PR's title and description are the one place the repository says,
in the vocabulary of a bug report, which files a problem lived in. The
history leg of code.search scores that text with the SAME tokenizer the
chunk lexical leg uses (`code_tokens`), so a query and a PR description
tokenize byte-for-byte alike — the lemmatize.py / tokenize.py convention.

What is stored per PR:

* `lexemes`  — space-joined `code_tokens` over title + description +
  the titles of the issues the description links, with the PR-template
  boilerplate stripped first. The template lines ("Changelog category
  (leave one):", the category menu, the CI links block, HTML comments,
  checkbox lists, bare URLs) appear on nearly every PR and carry no
  localization signal; left in, they would give every PR the same
  hundred tokens and flatten the idf of the words that matter. The Loom
  decisions block (`server.memory.domain.pr_block`) goes too: it restates
  decisions recorded elsewhere.
* `linked_issues` — issue numbers the description closes/fixes/resolves,
  as `#123` or as a full `/issues/123` URL, taken from the FULL body
  without its Loom decisions block at fetch time (the stored excerpt is
  capped at BODY_EXCERPT_CHARS).

The row builder over these, `pr_history_row` in the store's row builders, is
the single place the worker, the backfill CLI and the lexeme backfill assemble a
`code_pr_history` row, so the three write the same shape.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from server.code.domain.extract.tokenize import code_tokens
from server.core.hashing import as_valid_unicode
from server.core.html_comments import drop_comments
from server.memory.domain.decision_statement import collapse_ws
from server.memory.domain.pr_block import strip_block

# The stored `body_excerpt`: the start of the description, where the changelog
# category sits.
BODY_EXCERPT_CHARS: Final = 2000

# (?i)(fix|close|resolve)\w*\s*:?\s*#(\d+) — plus the URL spelling GitHub
# also auto-links ("Closes: https://github.com/Org/Repo/issues/123"). The space runs are
# possessive: two greedy runs around an optional colon split a long run every way.
LINKED_ISSUE_RE = re.compile(
    r"(?i)\b(?:fix|close|resolve)\w*\s*+(?::\s*+)?(?:#|https?://github\.com/[\w.-]+/[\w.-]+/issues/)(\d+)"
)

_CI_BLOCK_RE = re.compile(
    r"<!-- CI automatic block start.*?(?:<!-- CI automatic block end[^>]*-->|$)", re.S
)
_URL_RE = re.compile(r"https?://\S+")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s")
_CHECKBOX_RE = re.compile(r"^\s*[-*]\s*\[[ xX]\]")
_CI_LINK_LINE_RE = re.compile(r"^\s*(Workflow|Sync PR|Job|Report)\s*\[\[", re.I)

# The changelog category menu of the ClickHouse PR template: a body keeps
# exactly one of these as a short bullet, and the bullet names a category,
# not a place. Matched only as a bullet line, so prose that happens to
# begin "Improvement of ..." survives.
_CATEGORY_MENU = (
    "not for changelog",
    "bug fix",
    "critical bug fix",
    "improvement",
    "new feature",
    "performance improvement",
    "backward incompatible change",
    "build/testing/packaging improvement",
    "documentation",
    "experimental feature",
    "ci fix or improvement",
)
_CATEGORY_MAX_LEN = 100

# Prose boilerplate the template or a bot leaves in the body.
_PROSE_BOILERPLATE = (
    "changelog category (leave one)",
    "changelog entry (a",
    "documentation entry for user-facing changes",
    "modify your ci run",
    "this pull request is opened automatically",
    "generated with [claude code]",
)

_MAX_ISSUES = 20


def linked_issues(body: str) -> list[int]:
    """Issue numbers the body closes / fixes / resolves, first-seen order,
    de-duplicated, at most 20."""
    out: list[int] = []
    for m in LINKED_ISSUE_RE.finditer(body or ""):
        n = int(m.group(1))
        if n and n not in out:
            out.append(n)
        if len(out) >= _MAX_ISSUES:
            break
    return out


def strip_pr_template(body: str) -> str:
    """The description minus the PR-template boilerplate: the Loom decisions
    block, HTML comments and the CI links block, markdown headings, checkbox
    items, the changelog category menu, CI report lines and bare URLs. Prose,
    code spans and identifiers survive — those are the signal."""
    text = _CI_BLOCK_RE.sub(" ", strip_block(body or ""))
    text = drop_comments(text)
    kept: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if _HEADING_RE.match(line) or _CHECKBOX_RE.match(line) or _CI_LINK_LINE_RE.match(line):
            continue
        low = s.lower()
        if any(low.startswith(t) for t in _PROSE_BOILERPLATE):
            continue
        if s[0] in "-*" and len(s) <= _CATEGORY_MAX_LEN:
            item = s.lstrip("-* ").lower()
            if any(item == t or item.startswith(t + " (") for t in _CATEGORY_MENU):
                continue
        kept.append(_URL_RE.sub(" ", line))
    return "\n".join(kept)


def strip_for_read_back(title: str, body: str) -> str:
    """What read-back reads of a merged PR: its title, then its description
    without the Loom block, HTML comments, the CI links block and checkbox
    lines. LF, each lone surrogate as `?`, so the text is what a stored row holds."""
    text = _CI_BLOCK_RE.sub(" ", strip_block(body or "").replace("\r\n", "\n"))
    lines = [ln for ln in drop_comments(text).split("\n") if not _CHECKBOX_RE.match(ln)]
    kept = "\n".join(lines).strip()
    head = collapse_ws(title)
    return as_valid_unicode(f"{head}\n\n{kept}" if head and kept else head or kept)


def pr_lexemes(title: str, body: str, issue_titles: Iterable[str] = ()) -> str:
    """The exact string stored in code_pr_history.lexemes."""
    parts = [title or "", strip_pr_template(body), *issue_titles]
    return " ".join(code_tokens("\n".join(p for p in parts if p)))
