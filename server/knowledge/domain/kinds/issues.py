"""One issue as one document, for every tracker: five head lines, the body, then each
comment oldest first under its author and time, with Markdown hygiene outside code, and a
turn map whose turns are the body and each comment. Pure: no I/O.

Hygiene removes what a reader of the rendered issue never sees: HTML comments (the
prompts of an issue template), and images and `<img>` tags, each replaced by its alt text
unless that is empty or the placeholder `image`. Fenced and indented code and inline code
spans are left as they are, and every other character is kept byte for byte: no
whitespace is stripped and no Unicode normalization is applied.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from server.knowledge.domain.discussion import (
    DOCUMENT_MAX_BYTES,
    Participant,
    Turn,
    TurnMap,
    block_spans,
    fit_blocks,
)

# Why a comment is left out of the text, each counted in `ComposedIssue.dropped`.
DROP_REASONS = ("ignored_author", "hidden", "empty")
# Alt texts that name nothing, compared case-folded after stripping: an image or tag with
# one of them is removed rather than replaced.
_PLACEHOLDER_ALTS = frozenset({"", "image"})


@dataclass(frozen=True, slots=True)
class IssueComment:
    author: str  # the display name or login; '' when the tracker names none
    author_id: str  # the tracker's user id; '' when none
    non_human: bool  # a bot, app or integration account
    created_at: datetime  # UTC
    url: str  # the comment's own link; '' when the tracker gives none
    body: str
    hidden: bool  # hidden or minimized upstream: left out and counted


@dataclass(frozen=True, slots=True)
class IssueRecord:
    number: str  # as the tracker shows it: "#12", "ENG-12"
    title: str
    url: str  # the issue's own link, which the body's turn cites
    container_label: Literal["Repository", "Team"]
    container: str
    state: str  # as shown: "open", "closed (completed)"
    labels: tuple[str, ...]
    author: str
    author_id: str
    author_non_human: bool
    opened_at: datetime  # UTC
    body: str
    comments: tuple[IssueComment, ...]  # any order; composed oldest first
    extra_head: tuple[tuple[str, str], ...] = ()  # more head lines, each `key: value`


@dataclass(frozen=True, slots=True)
class IgnoreLists:
    labels: frozenset[str] = frozenset()
    issue_authors: frozenset[str] = frozenset()  # their issues are not composed
    comment_authors: frozenset[str] = frozenset()  # their comments are left out


@dataclass(frozen=True, slots=True)
class ComposedIssue:
    text: str
    turns: tuple[Turn, ...]  # the body, then each comment the text holds; sorted, disjoint
    participants: tuple[Participant, ...]
    dropped: Mapping[str, int]  # comments left out, by each of DROP_REASONS
    cut_comments: int  # the oldest comments the size bound left out

    def turn_map(self, *, topic: str, item_time: datetime) -> TurnMap:
        """The document's turn map; `item_time` is the issue's last update."""
        return TurnMap(
            "chat",
            "issue_thread",
            item_time,
            "turn",
            None,
            "",
            topic,
            self.participants,
            self.turns,
            (),
            False,
        )


def _omitted(count: int) -> str:
    return f"{count} earlier comment{' is' if count == 1 else 's are'} not included."


def _head(record: IssueRecord) -> str:
    labels = f" · Labels: {', '.join(record.labels)}" if record.labels else ""
    return "\n".join(
        [
            f"{record.number} {record.title}",
            f"{record.container_label}: {record.container}",
            f"State: {record.state}{labels}",
            f"Author: {record.author or 'unknown'}",
            f"Opened: {record.opened_at:%Y-%m-%d}",
            *(f"{key}: {value}" for key, value in record.extra_head),
        ]
    )


def _participants(
    said: Sequence[IssueComment],
) -> tuple[tuple[Participant, ...], dict[str, int]]:
    """One participant per distinct author of `said`, keyed by the tracker's id or else
    the name, in the order they first write, with each key's index."""
    index: dict[str, int] = {}
    people: list[Participant] = []
    for c in said:
        key = c.author_id or c.author
        if key and key not in index:
            index[key] = len(people)
            people.append(Participant(c.author, "", c.author_id, c.non_human))
    return tuple(people), index


def compose_issue(
    record: IssueRecord, ignore: IgnoreLists, *, max_bytes: int = DOCUMENT_MAX_BYTES
) -> ComposedIssue | None:
    """The issue's document, or None when its author or one of its labels is ignored.

    The text is the head lines, the cleaned body when it holds text, then, oldest first,
    each comment that is not hidden, not by an ignored author and not empty once cleaned,
    as `<author> commented at <time>:` over its cleaned body. Past `max_bytes` the head
    and the body stay, the oldest comments leave first and one line counts them. A label
    or an author matches whole and in its stored case."""
    if record.author in ignore.issue_authors or not ignore.labels.isdisjoint(record.labels):
        return None
    dropped = dict.fromkeys(DROP_REASONS, 0)
    said: list[tuple[str, IssueComment]] = []
    for c in sorted(record.comments, key=lambda c: (c.created_at, c.url)):
        if c.hidden:
            dropped["hidden"] += 1
        elif c.author in ignore.comment_authors:
            dropped["ignored_author"] += 1
        elif not (text := clean_markdown(c.body)).strip():
            dropped["empty"] += 1  # a template's prompts and nothing else
        else:
            when = f"{c.created_at:%Y-%m-%dT%H:%M:%SZ}"
            said.append((f"{c.author or 'unknown'} commented at {when}:\n{text}", c))
    head = _head(record)
    body = clean_markdown(record.body)
    # The body is the issue author's first turn, cited by the issue's own link.
    opener = IssueComment(
        author=record.author,
        author_id=record.author_id,
        non_human=record.author_non_human,
        created_at=record.opened_at,
        url=record.url,
        body=body,
        hidden=False,
    )
    fixed: list[tuple[str, IssueComment | None]] = [(head, None)]
    if body.strip():
        fixed.append((body, opener))
    parts, cut = fit_blocks(fixed, said, _omitted, max_bytes)
    people, index = _participants([opener, *(c for _, c in said[cut:])])
    turns = tuple(
        Turn(
            n,
            by.author,
            index.get(by.author_id or by.author, -1),
            None,
            None,
            by.created_at,
            start,
            end,
            by.url,
            None,
            author_kind="bot" if by.non_human else "person",
        )
        for n, (start, end, by) in enumerate(block_spans(parts), 1)
    )
    return ComposedIssue("\n\n".join(text for text, _ in parts), turns, people, dropped, cut)


# A fence opens at a line whose stripped start is a run of three or more backticks or
# tildes; a backtick fence's info string holds no backtick (CommonMark).
_FENCE = re.compile(r"\s*(`{3,}|~{3,})(.*)")
# Where a construct hygiene reads may start: a backtick run (an inline code span), an HTML
# comment, an image or an `<img>` tag.
_START = re.compile(r"`+|<!--|!\[|<img\b", re.IGNORECASE)
_TICKS = re.compile(r"`+")
_BLANK_LINE = re.compile(r"^[ \t\r]*$", re.MULTILINE)
# `![alt](destination "title")` or `![alt][ref]`, on one line.
_IMAGE = re.compile(r"!\[([^\]\n]*)\](?:\((?:[^()\n]|\([^()\n]*\))*\)|\[[^\]\n]*\])")
_ALT = re.compile(r"""\salt\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""", re.IGNORECASE)


def clean_markdown(text: str) -> str:
    """`text` with its HTML comments removed and its images and `<img>` tags replaced by
    their alt text, or removed when that is empty or `image`, outside fenced code,
    indented code and inline code spans. A line that held text and is blank only because
    of a removal is dropped; every other character is kept as it is. A fence that never
    closes stops the hygiene: every line from it on is kept as it is."""
    lines = text.split("\n")
    out: list[str] = []
    start = 0  # the first line of the run of prose being read
    i = 0
    code_before = False  # the line before was indented code
    while i < len(lines):
        line = lines[i]
        fence = _fence(line)
        # Indented code follows a blank line, the start of the text or more indented code,
        # so a line indented under a list item is not code.
        indented = line.startswith(("    ", "\t")) and (
            code_before or i == 0 or not lines[i - 1].strip()
        )
        if not (fence or indented):
            code_before = False
            i += 1
            continue
        out += _prose(lines[start:i])
        if fence:
            close = next((j for j in range(i + 1, len(lines)) if _closes(lines[j], fence)), None)
            if close is None:
                return "\n".join(out + lines[i:])
            out += lines[i : close + 1]
            i, code_before = close + 1, False
        else:
            out.append(line)
            i, code_before = i + 1, True
        start = i
    return "\n".join(out + _prose(lines[start:]))


def _fence(line: str) -> str:
    """The backtick or tilde run that opens a fence at `line`; '' when it opens none."""
    m = _FENCE.match(line)
    if m is None or (m.group(1)[0] == "`" and "`" in m.group(2)):
        return ""
    return m.group(1)


def _closes(line: str, fence: str) -> bool:
    """Whether `line` closes `fence`: a run of its character at least as long, and nothing
    after it but whitespace."""
    s = line.lstrip()
    run = len(s) - len(s.lstrip(fence[0]))
    return run >= len(fence) and not s[run:].strip()


def _prose(lines: Sequence[str]) -> list[str]:
    """A run of prose lines with each edit of `_edits` applied, less the lines an edit
    left blank."""
    if not lines:
        return []
    run = "\n".join(lines)
    pieces: list[tuple[str, bool]] = []  # (text, whether an edit put it there)
    at = 0
    for start, end, shown in _edits(run):
        pieces += [(run[at:start], False), (shown, True)]
        at = end
    pieces.append((run[at:], False))
    out: list[str] = []
    line, edited = "", False
    for text, edit in pieces:
        if edit:
            line, edited = line + text, True
            continue
        first, *rest = text.split("\n")
        line += first
        for part in rest:
            if line.strip() or not edited:
                out.append(line)
            line, edited = part, False
    if line.strip() or not edited:
        out.append(line)
    return out


def _edits(run: str) -> Iterator[tuple[int, int, str]]:
    """Each HTML comment, image and `<img>` tag of a run of prose outside its inline code
    spans, in order, as (start, end, the text shown in its place). Constructs are read
    left to right and the first to start wins, so a code span inside a comment is part of
    the comment, and a comment inside a code span is code."""
    ticks = [m.span() for m in _TICKS.finditer(run)]
    tick_at = {start: k for k, (start, _) in enumerate(ticks)}
    closer = _next_same_length(ticks)
    blanks = [m.start() for m in _BLANK_LINE.finditer(run)]
    # Once one opening finds no end after it, no later one can: each is looked for once.
    comment_ends = tag_ends = True
    at = 0
    while m := _START.search(run, at):
        start, token, at = m.start(), m.group(), m.end()
        if token[0] == "`":
            # A backtick run opens a code span closed by the next run of as many backticks
            # in the same paragraph; a run with none is text (CommonMark).
            k = tick_at[start]
            j = closer[k]
            if j is not None and not _blank_between(blanks, ticks[k][1], ticks[j][0]):
                at = ticks[j][1]
        elif token == "<!--":
            end = run.find("-->", at) if comment_ends else -1
            comment_ends = end >= 0
            if comment_ends:
                at = end + 3
                yield start, at, ""
        elif token == "![":
            if image := _IMAGE.match(run, start):
                at = image.end()
                yield start, at, _shown(image.group(1))
        else:
            end = run.find(">", at) if tag_ends else -1
            tag_ends = end >= 0
            if tag_ends:
                alt = _ALT.search(run, at, end)
                value = next((v for v in alt.groups() if v is not None), "") if alt else ""
                at = end + 1
                yield start, at, _shown(value)


def _next_same_length(runs: Sequence[tuple[int, int]]) -> list[int | None]:
    """For each run, the index of the next run of the same length; None when none."""
    found: list[int | None] = [None] * len(runs)
    last: dict[int, int] = {}
    for k in range(len(runs) - 1, -1, -1):
        length = runs[k][1] - runs[k][0]
        found[k] = last.get(length)
        last[length] = k
    return found


def _blank_between(blanks: Sequence[int], lo: int, hi: int) -> bool:
    i = bisect_left(blanks, lo)
    return i < len(blanks) and blanks[i] < hi


def _shown(alt: str) -> str:
    return "" if alt.strip().casefold() in _PLACEHOLDER_ALTS else alt


__all__ = [
    "DROP_REASONS",
    "ComposedIssue",
    "IgnoreLists",
    "IssueComment",
    "IssueRecord",
    "clean_markdown",
    "compose_issue",
]
