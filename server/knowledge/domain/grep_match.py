"""knowledge.grep's matching, pure: the pattern compiled with RE2, the condition the
documents read keeps a document by, and the line scan. No I/O.

The condition only widens: every document holding a matching line satisfies it. A
case-sensitive literal is checked exactly (`position`); anything else by the literals every
match must hold (`grep_plan`, the code plane's planner), lowered as ClickHouse `lower()`
lowers them; a pattern with no such literal keeps every document. RE2 on each line decides.
"""

from __future__ import annotations

import time
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Literal

import re2

from server.code.domain.index import grep_plan
from server.core.caller_regex import compile_caller_regex
from server.core.errors import ValidationError
from server.knowledge.domain.doc_lines import LineIndex

Mode = Literal["literal", "regex"]
LINE_CHARS_MAX = 500  # not a setting: a matching line longer than this is cut around its match
LINE_BREAK = "pattern holds a line break; knowledge.grep matches one line at a time"
CUT = "…"
# The bytes lowered at a time when the needles are looked for regardless of ASCII case.
_WINDOW = 1 << 20  # not a setting: every value finds the same lines; it bounds the lowered copy


@dataclass(frozen=True)
class GrepMatcher:
    rx: Any  # compiled RE2 (google-re2 has no type information)
    needles: tuple[bytes, ...]  # a matching line holds one of these; () = every line may match
    folded: bool  # needles are ASCII-lowered: compare with the ASCII-lowered text
    sql: str  # the condition over `content`; "1" keeps every document
    params: dict[str, Any]  # its parameters (named gq_*)


@dataclass(frozen=True)
class DocText:
    namespace: str
    source_uri: str
    data: bytes  # the served text of a hit row, UTF-8 encoded once; b'' otherwise
    hit: bool
    # False for a hit row whose text was not served: it counts in stop positions, not in
    # scanned_documents.
    counted: bool = True
    # The hidden passages the served text lists, as (first line, last line, reason) in
    # line order: a matching line inside one is labelled with its reason.
    hidden: tuple[tuple[int, int, str], ...] = ()


@dataclass(frozen=True)
class Found:
    namespace: str
    source_uri: str
    line: int
    text: str
    before: tuple[str, ...]
    after: tuple[str, ...]
    hidden: str = ""  # the reason of the listed hidden passage the line lies in


@dataclass(frozen=True)
class Scanned:
    found: list[Found]
    documents: int  # rows consumed, for the stop position: all, or through the row `room` ended in
    counted: int  # of those, the rows with DocText.counted: what scanned_documents adds
    stopped_by: Literal["", "room", "deadline"]

    def merged(self, later: Scanned) -> Scanned:
        """This scan followed by `later`, the scan of the rows after it."""
        return Scanned(
            [*self.found, *later.found],
            self.documents + later.documents,
            self.counted + later.counted,
            later.stopped_by,
        )


def build(pattern: str, mode: Mode, ignore_case: bool) -> GrepMatcher:
    """The matcher of a request; ValidationError (422, reason `bad_pattern`) naming what RE2
    refused, with its `refused` and `position`, or a literal holding a line break."""
    if mode == "literal" and ("\n" in pattern or "\r" in pattern):
        raise ValidationError(LINE_BREAK, reason="bad_pattern")
    source = re2.escape(pattern) if mode == "literal" else pattern
    try:
        rx = compile_caller_regex(source, case_sensitive=not ignore_case, match_only=True)
    except ValidationError as e:
        raise ValidationError(e.message, reason="bad_pattern", **e.extra) from None
    if mode == "literal" and not ignore_case:
        return GrepMatcher(
            rx,
            (pattern.encode(),),
            folded=False,
            sql="position(content, {gq_needle:String}) > 0",
            params={"gq_needle": pattern},
        )
    plan = grep_plan.plan_regex(source, ignore_case=ignore_case)
    sql, params = grep_plan.to_sql(plan, prefix="gq")
    # ASCII-lowered whatever the case mode, so they compare with the lowered text.
    needles = tuple(n.encode() for n in grep_plan.scan_needles(plan, ignore_case=True))
    return GrepMatcher(rx, needles, folded=True, sql=sql or "1", params=params)


def candidate_lines(data: bytes, index: LineIndex, m: GrepMatcher) -> list[int] | None:
    """The lines (from 1, ascending) of the UTF-8 text `data` that hold one of `m.needles`;
    None when every line may match. Never leaves out a matching line: the search runs on
    the raw bytes, where a line keeps its carriage return, which only adds candidates."""
    if not m.needles:
        return None
    found: set[int] = set()
    for text, base, end in _searched(data, m):
        for needle in m.needles:
            found.update(_lines_holding(text, needle, index, base, end))
    return sorted(found)


def _searched(data: bytes, m: GrepMatcher) -> Iterator[tuple[bytes, int, int]]:
    """The bytes the needles are looked for in, each as (bytes, its offset in `data`, the
    offset in it a hit must start before): `data` itself, or when `m.folded` its windows,
    each ASCII-lowered once for every needle (as ClickHouse `lower()`), so the transient
    copy stays one window whatever the text's size. A window overlaps the next by the
    longest needle's length less one, so a needle across its edge is found in it."""
    if not m.folded:
        yield data, 0, len(data)
        return
    overlap = max(map(len, m.needles)) - 1
    for base in range(0, len(data), _WINDOW):
        yield data[base : base + _WINDOW + overlap].lower(), base, _WINDOW


def _lines_holding(
    text: bytes, needle: bytes, index: LineIndex, base: int, end: int
) -> Iterator[int]:
    """The lines holding `needle` at an offset of `text` below `end`, ascending; `text` is
    the document's bytes from offset `base`. One hit a line is enough: the search goes on
    after the line's end."""
    i = text.find(needle)
    while i != -1 and i < end:
        line = index.line_of(base + i)
        yield line
        i = text.find(needle, index.end_of(line) + 1 - base)


def scan_rows(
    rows: Iterable[DocText],
    m: GrepMatcher,
    *,
    context: int,
    resume: tuple[str, str, int] | None,
    room: int,
    deadline: float | None,
) -> Scanned:
    """The matching lines of `rows` in order, at most `room`, with context; `resume`
    (namespace, source_uri, line) skips that document's lines up to `line`. Stops before a
    hit row once `time.monotonic()` passes `deadline` (None: never)."""
    found: list[Found] = []
    documents = counted = 0
    for row in rows:
        if row.hit and deadline is not None and time.monotonic() >= deadline:
            return Scanned(found, documents, counted, "deadline")
        documents += 1
        counted += row.counted
        if not row.hit:
            continue
        after_line = resume[2] if resume and (row.namespace, row.source_uri) == resume[:2] else 0
        found += _document_lines(
            row, m, context=context, after_line=after_line, room=room - len(found)
        )
        if len(found) == room:
            return Scanned(found, documents, counted, "room")
    return Scanned(found, documents, counted, "")


def _document_lines(
    row: DocText, m: GrepMatcher, *, context: int, after_line: int, room: int
) -> list[Found]:
    """The matching lines of one document after `after_line`, at most `room`, each with
    its context: the lines before start after the last line already shown, and the lines
    after stop before the next match, so no line is shown twice."""
    lines = LineIndex(row.data)
    candidates = candidate_lines(row.data, lines, m)
    numbers = range(1, len(lines) + 1) if candidates is None else candidates
    hits: list[tuple[int, int]] = []  # (line number, match start)
    for n in numbers:
        if n <= after_line:
            continue
        mo = m.rx.search(lines[n - 1])
        if mo is not None:
            hits.append((n, mo.start()))
            if len(hits) == room:
                break
    found: list[Found] = []
    shown = after_line  # the last line of the document this answer shows
    for i, (n, start) in enumerate(hits):
        lo = max(n - context, shown + 1, 1)
        following = hits[i + 1][0] if i + 1 < len(hits) else len(lines) + 1
        hi = min(n + context, len(lines), following - 1)
        found.append(
            Found(
                row.namespace,
                row.source_uri,
                n,
                _cut(lines[n - 1], start),
                tuple(_cut(lines[k], 0) for k in range(lo - 1, n - 1)),
                tuple(_cut(lines[k], 0) for k in range(n, hi)),
                _hidden_at(row.hidden, n),
            )
        )
        shown = max(n, hi)
    return found


def _hidden_at(passages: tuple[tuple[int, int, str], ...], line: int) -> str:
    """The reason of the passage of `passages` that holds `line`; '' outside them."""
    i = bisect_right(passages, line, key=lambda p: p[0]) - 1
    return passages[i][2] if i >= 0 and passages[i][1] >= line else ""


def _cut(line: str, start: int) -> str:
    """`line` as it is up to LINE_CHARS_MAX characters; else the LINE_CHARS_MAX characters
    from a quarter of that before `start` (kept inside the line), marked with CUT on each
    side that was cut."""
    if len(line) <= LINE_CHARS_MAX:
        return line
    begin = max(0, min(start - LINE_CHARS_MAX // 4, len(line) - LINE_CHARS_MAX))
    end = begin + LINE_CHARS_MAX
    return (CUT if begin else "") + line[begin:end] + (CUT if end < len(line) else "")
