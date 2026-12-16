"""Unified-diff parsing for the ops that take a diff: the changed lines on the side the
index holds, the new-side ranges and the hunk context names, and the touched definitions
those lines sit in.
"""

from __future__ import annotations

import posixpath
import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Collection, Iterable
from typing import Any, Literal, NamedTuple

from server.code.domain.extract.registration import is_registration_caller
from server.code.domain.extract.treesitter import lang_for_path
from server.code.domain.index import coverage_runs as cr
from server.code.domain.index.cpp_members import (
    declared_name,
    member_line,
    names_call,
    parameter_types,
)
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.index.verdicts import is_graphed_path
from server.code.domain.lines_since import HUNK_HEADER

# What a diff's changed lines are matched against. A class is a definition a diff can edit
# outside every method (an attribute, a decorator), and a line of its body is not the
# method's below it.
DEFINITION_KINDS = ("function", "method", "fixture", "class")
# Where a line `place_lines` leaves unmapped sits: an old line the diff removes or
# replaces, the old line a run of added lines with no text in the diff follows, or a new
# line it adds.
Side = Literal["removed", "inserted", "added"]
# A diff's new side, per path: the extents of its functions there, `(start_line,
# end_line, seed)`, where `seed` is the id of the definition row a line the diff adds there
# is placed on, or a function's own when the index holds none (`paired_extents`), and ''
# for a function no row pairs with, whose lines are placed on none. A path it does not
# name has a new side nobody read.
NewSide = dict[str, list[tuple[int, int, str]]]


_ASCII_SPACE = " \t\f\v\r"


def is_blank(text: str) -> bool:
    """Whether a changed line is blank: spaces, tabs, form feeds, vertical tabs and a
    carriage return. A no-break space or another Unicode space is text."""
    return not text.strip(_ASCII_SPACE)


# A line inside a block comment: `* ` and a doxygen command, or `* ` and two words or more
# (`_comment_line` rejects the ones a continued expression or declarator can spell).
_COMMENT_BODY = re.compile(
    r"\* (?:[A-Za-z][\w']*(?: +[A-Za-z][\w'-]*[.,:;!?]?)+|[@\\](?![uU][0-9A-Fa-f]|u\{|N\{)\w.*)"
)
# A line end that continues the line onto the next: a backslash, or the trigraph for one.
_CONTINUES = ("\\", "??/")
# Words that continue an expression or a declarator after `* `.
_CODE_WORDS = frozenset(
    "and bitand bitor compl not or xor sizeof alignof alignas asm operator new delete const "
    "volatile restrict".split()
)


def _comment_line(line: str) -> bool:
    """Whether a stripped C++ line is a comment that opens or closes nothing and does not
    continue onto the next line (`_CONTINUES`): a `//` comment, or a line inside a block
    comment (`_COMMENT_BODY`). A line holding `/*` or `*/` is code: inside a block
    comment the diff leaves as it was, a `*/` ends that comment, and the hunk need not
    show where it opened."""
    if "/*" in line or "*/" in line or line.endswith(_CONTINUES):
        return False
    if "\r" in line:
        return False  # a compiler ends a line at a lone carriage return too
    if line.startswith("//"):
        return True
    if line.endswith((";", ",")):
        return False
    if _COMMENT_BODY.fullmatch(line) is None:
        return False
    if line[2:3] in ("@", "\\"):
        return True
    words = set(re.findall(r"\w+", line[2:]))  # `and-b` is `and`, `-`, `b` to the lexer
    if any("_" in w or (len(w) > 1 and w.isupper()) for w in words):
        return False  # a macro, as in `* NONNULL p` or `* p MAYBE_UNUSED` of a declarator
    return not words & _CODE_WORDS


def inert_lines(
    lines: dict[int, str],
    path: str,
    *,
    continued: frozenset[int],
    unseen: frozenset[int],
) -> set[int]:
    """The lines of one side of `path` the diff changes (`lines`, by line) that change
    nothing a program does: blank lines (`is_blank`), and in C++ a `//`, prose or
    doxygen comment line (`_comment_line`). A blank or comment line after a line that
    continues (`_CONTINUES`: a changed line above it, or the hunk's line above its run,
    `continued`) ends that line's macro or statement, so it is a change; so is a comment
    that starts a run the hunk shows no line above (`unseen`), or follows only blank
    lines of one, which may sit below such a line (a blank line there is exempt); and so
    is a blank Python line on line 1 or 2, or a blank shell line on line 1, which moves
    the lines an interpreter line and an encoding cookie are read on. A line of another
    language is inert only when blank: a Python `#` line may sit inside a module's
    string. The rule reads the changed lines and the line above each run alone: a
    comment-like C++ line inside a raw string literal or a macro argument, or a
    declarator line whose macro is not spelled in capitals or with `_`, reads as a
    comment, as a blank one does."""
    lang = lang_for_path(path)
    blank = {n for n, t in lines.items() if is_blank(t)}
    quiet: set[int] = set()
    if lang == "cpp":
        quiet = {n for n, t in lines.items() if _comment_line(t.strip(_ASCII_SPACE))}
    # a blank line in an unseen position stays exempt, so a comment below only blank lines
    # of the run is unseen too: it keeps a change there visible
    shielded = set(unseen)
    for n in unseen:
        m = n
        while m in blank and m + 1 in lines:
            m += 1
            shielded.add(m)
    quiet = (quiet - shielded) | blank
    if lang == "python":
        quiet -= {1, 2}  # the lines an interpreter line and an encoding cookie are read on
    elif lang == "shell":
        quiet -= {1}  # the line an interpreter line is read on
    return {
        n
        for n in quiet
        if n not in continued and not lines.get(n - 1, "").rstrip().endswith(_CONTINUES)
    }


class Insertion(NamedTuple):
    """A run of added lines that replaces nothing. The two flags are read from the added
    text, so a hunk sent without its lines leaves both False."""

    # The old line the run follows (0 at the top of the file).
    after: int
    # Every added line is a decorator or annotation (`@name`): the run decorates the
    # definition that starts on the next line. A new function added there has other lines.
    decorates: bool = False
    # The first added line is indented at least as deep as the old line above it: where
    # indentation is the block structure, the run continues the block that line closes.
    continues: bool = False


class Block(NamedTuple):
    """A run of changed lines between two context lines, as the hunk shows them: the old
    lines `after + 1` on that it removes, and the lines it adds from new line `new` on."""

    after: int
    new: int
    removed: tuple[str, ...]
    added: tuple[str, ...]
    # The context line above the run, None when the hunk did not show one.
    above: str | None = None


class Hunk(NamedTuple):
    """What one hunk changes on the old side, the revision the index holds: a diff of a
    working tree starts from HEAD, a pull request's from its merge base."""

    # The function git named in the hunk header, '' when it named none.
    name: str
    # Old-side line ranges the hunk deletes or replaces, inclusive.
    removed: tuple[tuple[int, int], ...]
    # The runs of added lines that replace nothing.
    inserted: tuple[Insertion, ...]
    # Its runs of changed lines with their text; none for a hunk sent without its lines.
    blocks: tuple[Block, ...] = ()
    # Its header's new-side range: the first line and how many lines it holds.
    new: tuple[int, int] = (0, 0)
    # The old-side lines it shows, context and removed, as (line, text).
    old_lines: tuple[tuple[int, str], ...] = ()


def _hunk_context_name(ctx: str) -> str:
    """Function name from a hunk header's context (`@@ … @@ void
    BaseSettings<TTraits>::write(WriteBuffer & out)` → `BaseSettings::write`).
    Empty for non-function context (`public:`, a comment, a bare `try`). The coding-agent
    hooks compute this name, or none where the context is value-like or credential-shaped,
    before sending a diff (`hunkFunctionName` in
    integrations/claude-code-plugin/lib/loom-client.mjs; tests/unit/test_hook_diff_headers.py
    holds the two together)."""
    ctx = ctx.strip()
    if not ctx or "(" not in ctx:
        return ""
    head: str = ctx.split("(", 1)[0].strip()
    # drop template arguments (two passes for one level of nesting), keep scope operators
    head = re.sub(r"<[^<>]*>", "", head)
    head = re.sub(r"<[^<>]*>", "", head)
    tokens = head.split()
    if not tokens:
        return ""
    cand: str = tokens[-1].strip("&*")
    if cand in {"if", "for", "while", "switch", "return", "catch", "sizeof", "decltype"}:
        return ""
    if not re.fullmatch(r"~?[A-Za-z_]\w*(::~?[A-Za-z_]\w*)*", cand):
        return ""
    return cand


_HUNK_RE = re.compile(HUNK_HEADER + r"(.*)$")
# The line ends `str.splitlines` reads besides a newline: a hunk header's context ends at
# the first, as the hooks' `diffHeaders` cuts it
_CONTEXT_END_RE = re.compile("[\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _parse_unified_diff_full(
    diff: str,
) -> tuple[dict[str, list[tuple[int, int]]], dict[str, set[str]], dict[str, list[Hunk]]]:
    """(ranges, header_names, changes): per path, the NEW-side line ranges, the function
    names git put in the hunk headers (`@@ … @@ <context>`), and each hunk's OLD-side
    changed lines. A hunk sent without its lines (the coding-agent hooks send headers
    only, from a zero-context diff) changes what its header's old range says: `-12,3`
    replaces lines 12 to 14, `-12,0` inserts after line 12. With context lines in a
    headers-only diff the range includes them."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    names: dict[str, set[str]] = {}
    changes: dict[str, list[Hunk]] = {}
    # Split on newlines alone: `splitlines` also splits a form feed or another separator
    # inside a line, and the hunk's counts no longer match its lines. The newline that
    # ends the last line opens no line of its own.
    lines = [x.removesuffix("\r") for x in diff.removesuffix("\n").split("\n")]
    path = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.startswith("+++ "):
            p = line[4:].strip()
            if p.startswith("b/"):
                p = p[2:]
            path = "" if p == "/dev/null" else p
            if path:
                ranges.setdefault(path, [])
                names.setdefault(path, set())
                changes.setdefault(path, [])
            continue
        m = _HUNK_RE.match(line) if path and line.startswith("@@") else None
        if not m:
            continue
        old_start, old_count = int(m.group(1)), int(m.group(2) or 1)
        start, count = int(m.group(3)), int(m.group(4) or 1)
        ranges[path].append((start, max(start, start + count - 1)))
        nm = _hunk_context_name(_CONTEXT_END_RE.split(m.group(5) or "", maxsplit=1)[0])
        if nm:
            names[path].add(nm)
        body = _hunk_body(lines, i, (old_start, start), old_count, count)
        removed, inserted, blocks, shown, i = body
        if not removed and not inserted:
            if old_count:
                removed = [(old_start, old_start + old_count - 1)]
            else:
                inserted = [Insertion(old_start)]
        changes[path].append(
            Hunk(nm, tuple(removed), tuple(inserted), blocks, (start, count), shown)
        )
    return ranges, names, changes


def changed_line_names(diff: str) -> list[str]:
    """One `path:line` per run of changed lines of a unified diff, on its old side (the
    revision the index holds, or a commit it is read at), the file under its old path: the
    first line a run removes or rewrites, or for lines it adds the old line they follow
    (line 1 at the top of the file), or the line after it for a run of decorators. A name on
    a decorator whose `@` line the hunk shows, that line or a line of its call, moves down
    past the decorators below it, to the definition they decorate, where the parser's extent
    starts. In the diff's order, each name once. A file the diff adds, copies or deletes
    names no line, and neither does a path a name cannot spell as a location
    (`Makefile`)."""
    from server.code.app.symbol.resolve import _parse_location

    _, _, changes = _parse_unified_diff_full(diff)
    old_paths = _old_paths(diff)
    names: dict[str, None] = {}
    for new_path, hunks in changes.items():
        path = old_paths.get(new_path, new_path)
        if path is None or _parse_location(f"{path}:1") is None:
            continue
        for hunk in hunks:
            decorated = _decorated(dict(hunk.old_lines))
            lines = [start for start, _ in hunk.removed]
            lines += [
                insertion.after + 1 if insertion.decorates else max(insertion.after, 1)
                for insertion in hunk.inserted
            ]
            for line in sorted(lines):
                line = decorated.get(line, line)
                names.setdefault(f"{path}:{line}")
    return list(names)


def _old_paths(diff: str) -> dict[str, str | None]:
    """Each file's old path under its new one, from a `--- ` header followed by its `+++ `
    header; None when the file has no old side of its own to read: an added file, or a
    copy (`copy from`), whose `--- ` path is the unchanged file it was copied from."""
    out: dict[str, str | None] = {}
    copied = False
    before = ""
    for line in diff.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("diff --git "):
            copied = False
        elif line.startswith("copy from "):
            copied = True
        elif line.startswith("+++ ") and before.startswith("--- "):
            new = line[4:].strip().removeprefix("b/")
            was = before[4:].strip().removeprefix("a/")
            out.setdefault(new, None if copied or was == "/dev/null" else was)
        before = line
    return out


_DEFINES_RE = re.compile(r"\s*(async\s+def|def|class)\b")


def _decorated(shown: dict[int, str]) -> dict[int, int]:
    """Each old line of a decorator a hunk shows, from its `@` line through its call's
    lines, to the definition the decorators decorate: the first shown line below at the
    `@` line's depth that is a `def` or `class`, or the line past the shown text when the
    decorators run to its end. A line of a call whose `@` line the hunk does not show is
    not moved, nor are decorators whose definition the shown text does not reach (a line
    at their depth that is neither). Each shown line is walked once."""
    out: dict[int, int] = {}
    walked: set[int] = set()
    for n in sorted(shown):
        if n in walked or not _DECORATOR_RE.match(shown[n]):
            continue
        depth, k = _indent(shown[n]), n + 1
        while k in shown and not (_indent(shown[k]) <= depth and _DEFINES_RE.match(shown[k])):
            text = shown[k].strip()
            if _indent(shown[k]) <= depth and text and text[0] not in "@#)]}":
                break
            k += 1
        else:
            out.update(dict.fromkeys(range(n, k), k))
        walked.update(range(n, k))
    return out


def new_side_paths(changes: dict[str, list[Hunk]]) -> list[str]:
    """The changed files whose new side a brief places, of `_parse_unified_diff_full`'s
    changes: a source file in a graphed language, no test, that the diff adds lines to."""
    return [
        p
        for p, hunks in changes.items()
        if is_graphed_path(p)
        and not is_test_path(p)
        and any(b.added for h in hunks for b in h.blocks)
    ]


def _file_header_at(lines: list[str], i: int, *, body_seen: bool) -> bool:
    """Whether `lines[i]` opens the next file's header where a hunk's counts still expect
    lines: the hunk came without its lines, or with fewer than its header counts. A
    `--- ` and `+++ ` pair inside a body is a removed and an added line unless a hunk
    header (or the end of the diff) follows it."""
    line = lines[i]
    after = lines[i + 1 : i + 3] + ["@@", "@@"]  # the end of the diff reads as a header
    if line.startswith("+++ "):
        return not body_seen or after[0].startswith("@@")
    if line.startswith("--- ") and after[0].startswith("+++ "):
        return not body_seen or after[1].startswith("@@")
    return False


_DECORATOR_RE = re.compile(r"\s*@\w")


def _indent(text: str) -> int:
    text = text.expandtabs()
    return len(text) - len(text.lstrip())


def _insertion(after: int, added: list[str], above: str | None) -> Insertion:
    """The insertion of `added` after old line `after`, whose text is `above` when the
    hunk showed it."""
    lines = [a for a in added if a.strip()]
    if not lines:
        return Insertion(after)
    return Insertion(
        after,
        decorates=all(_DECORATOR_RE.match(a) for a in lines),
        continues=bool(above and above.strip()) and _indent(lines[0]) >= _indent(above or ""),
    )


def _hunk_body(
    lines: list[str], i: int, starts: tuple[int, int], old_left: int, new_left: int
) -> tuple[
    list[tuple[int, int]], list[Insertion], tuple[Block, ...], tuple[tuple[int, str], ...], int
]:
    """(removed, inserted, blocks, old lines shown, next index): the old-side changes of the
    hunk body starting at `lines[i]`, whose header's ranges start at `starts` (old, new),
    read for as long as the header's line counts last, and its runs of changed lines. A run
    of added lines that follows removed lines replaces them and is no insertion of its
    own."""
    removed: list[tuple[int, int]] = []
    runs: list[tuple[int, list[str], str | None]] = []  # (after, added lines, the line above)
    blocks: list[tuple[int, int, list[str], list[str], str | None]] = []  # Block's fields
    shown: list[tuple[int, str]] = []  # the old lines it shows
    # A zero-count range names the line the hunk follows, any other its first line.
    old = starts[0] if old_left else starts[0] + 1
    new = starts[1] if new_left else starts[1] + 1
    in_run = False  # inside a run of changed lines that already removed or inserted
    seen = False
    above: str | None = None  # the old line before the next one, when the hunk showed it
    adding: list[str] | None = None  # the added lines of an insertion still being read
    while i < len(lines) and (old_left > 0 or new_left > 0):
        line = lines[i]
        if line.startswith("\\"):  # "\ No newline at end of file"
            i += 1
            continue
        if _file_header_at(lines, i, body_seen=seen):
            break
        if line.startswith("-") and old_left > 0:
            if not in_run:
                blocks.append((old - 1, new, [], [], above))
            if in_run and removed and removed[-1][1] == old - 1:
                removed[-1] = (removed[-1][0], old)
            else:
                removed.append((old, old))
            above, adding = line[1:], None
            blocks[-1][2].append(line[1:])
            shown.append((old, line[1:]))
            old, old_left, in_run = old + 1, old_left - 1, True
        elif line.startswith("+") and new_left > 0:
            if not in_run:
                adding = []
                runs.append((old - 1, adding, above))
                blocks.append((old - 1, new, [], [], above))
            if adding is not None:
                adding.append(line[1:])
            blocks[-1][3].append(line[1:])
            new, new_left, in_run = new + 1, new_left - 1, True
        elif (line.startswith(" ") or not line) and old_left > 0 and new_left > 0:
            above, adding = line[1:], None
            shown.append((old, line[1:]))
            old, old_left, new_left, in_run = old + 1, old_left - 1, new_left - 1, False
            new += 1
        else:
            break
        seen = True
        i += 1
    text = tuple(Block(a, n, tuple(r), tuple(d), up) for a, n, r, d, up in blocks)
    return removed, [_insertion(*r) for r in runs], text, tuple(shown), i


def _name_matches(qualified: str, header_name: str) -> bool:
    """`BaseSettings::write` matches `DB::BaseSettings::write`; a bare
    `maskPresignedURLParameters` matches its qualified form; never the
    reverse (a bare header name must not match every `x::write`)."""
    if not header_name:
        return False
    if qualified == header_name or qualified.endswith("::" + header_name):
        return True
    return False


def _bare(name: str) -> str:
    return name.rsplit("::", 1)[-1]


def _span(r: dict[str, Any]) -> tuple[int, int]:
    start = int(r["start_line"] or 0)
    return start, max(start, int(r["end_line"] or 0))


def _clip(ranges: list[cr.Range], within: list[cr.Range]) -> list[cr.Range]:
    """The parts of `ranges` inside `within`; both sorted and disjoint."""
    out: list[cr.Range] = []
    j = 0
    for a, b in ranges:
        while j < len(within) and within[j][1] < a:
            j += 1
        k = j
        while k < len(within) and within[k][0] <= b:
            out.append((max(a, within[k][0]), min(b, within[k][1])))
            k += 1
    return out


def _innermost(
    rows: list[dict[str, Any]], points: list[int], *, gap: bool = False
) -> dict[int, dict[str, Any]]:
    """The innermost row whose span holds each of `points` (sorted); with `gap`, the
    innermost that holds the point and the line after it. `rows` is ordered widest span
    first, so the innermost is written last."""
    owner: dict[int, dict[str, Any]] = {}
    for r in rows:
        start, end = _span(r)
        for n in points[bisect_left(points, start) : bisect_right(points, end - gap)]:
            owner[n] = r
    return owner


def paired_extents(
    functions: list[tuple[int, int, str, str]],
    parser_rows: list[dict[str, Any]],
    definitions: list[dict[str, Any]],
) -> list[tuple[int, int, str]]:
    """One file's new side (`NewSide`) from its functions there, `(start_line, end_line,
    qualified_name, own seed)`. A function with a seed of its own (one an open PR adds,
    which the walk seeds) places its lines on itself. Any other pairs by qualified name
    with the index's parser-tier rows of the file (`parser_rows`), which the same parser
    named, and places its lines on the definition row that carries the paired row's id
    (`definitions`, one row per definition with every tier's id in `tier_ids`). A name the
    file holds as often on both sides pairs in line order. A name held a different number
    of times (an overload added or deleted), or one the index does not hold in the file,
    pairs none of its functions: their seed is '', and their lines are placed on no
    definition."""
    row_of = {
        sid: str(d["symbol_id"])
        for d in definitions
        if str(d.get("kind")) != "class"
        for sid in map(str, d.get("tier_ids") or [d["symbol_id"]])
    }
    old: dict[str, list[dict[str, Any]]] = {}
    for r in sorted(parser_rows, key=lambda r: _span(r)[0]):
        if str(r.get("kind")) != "class":
            old.setdefault(str(r["qualified_name"]), []).append(r)
    new: dict[str, list[tuple[int, int]]] = {}
    out: list[tuple[int, int, str]] = []
    for a, b, name, own in sorted(functions):
        if own:
            out.append((a, b, own))
        else:
            new.setdefault(name, []).append((a, b))
    for name, spans in new.items():
        rows = old.get(name, [])
        if len(rows) != len(spans):
            out += [(a, b, "") for a, b in spans]
            continue
        out += [
            (a, b, row_of.get(str(r["symbol_id"]), ""))
            for (a, b), r in zip(spans, rows, strict=True)
        ]
    return out


def _decorated_start(start: int, changed: dict[int, str]) -> int:
    """The first line of a Python definition whose `def` or `class` is line `start` on
    one side of a diff: the parser's extent starts there, and the decorators the diff
    changes directly above it (`changed`, that side's changed lines by number) are its
    lines too."""
    while start - 1 in changed and _DECORATOR_RE.match(changed[start - 1]):
        start -= 1
    return start


def _parents(rows: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """By `id` of each row, the innermost other row whose span holds it, for rows whose
    spans nest; one pass over the rows in line order with the open rows on a stack."""
    out: dict[int, dict[str, Any]] = {}
    stack: list[dict[str, Any]] = []
    for r in sorted(rows, key=lambda r: (_span(r)[0], -_span(r)[1])):
        while stack and _span(stack[-1])[1] < _span(r)[1]:
            stack.pop()
        if stack:
            out[id(r)] = stack[-1]
        stack.append(r)
    return out


def _widest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` as `_innermost` reads them: the innermost is written last."""
    return sorted(rows, key=lambda r: _span(r)[0] - _span(r)[1])


class _Placed:
    """One file's function extents on a diff's new side (`NewSide`), read for the
    definition row a line the diff adds is placed on. A Python function holds the
    decorators the diff adds above it (`_decorated_start`), as `_FileSpans` holds the
    ones it removes."""

    def __init__(
        self, extents: list[tuple[int, int, str]], hunks: list[Hunk], *, python: bool
    ) -> None:
        added = dict(_added_lines(hunks)) if python else {}
        self.rows = _widest_first(
            [
                {"start_line": _decorated_start(a, added), "end_line": b, "seed": s}
                for a, b, s in extents
            ]
        )

    def seeds(self, points: list[int]) -> dict[int, str]:
        """The seed of the innermost function that holds each of `points` (sorted): a
        definition row's id, a function's own, or '' for a function no row pairs with. A
        point no function holds is absent."""
        return {n: str(r["seed"]) for n, r in _innermost(self.rows, points).items()}


def _added_lines(hunks: list[Hunk]) -> list[tuple[int, str]]:
    """(new line, text) of every line the hunks add, in line order."""
    return [(b.new + k, t) for h in hunks for b in h.blocks for k, t in enumerate(b.added)]


def _removed_lines(hunks: list[Hunk]) -> dict[int, str]:
    """The text of every old line the hunks remove, by line."""
    return {b.after + 1 + k: t for h in hunks for b in h.blocks for k, t in enumerate(b.removed)}


class _FileSpans:
    """The definition rows of one file, read for where a changed line sits. A line holds
    the extents of the old side: a Python definition's holds the decorators the diff
    removes above it (`_decorated_start`), as `_Placed` holds the ones it adds."""

    def __init__(self, rows: list[dict[str, Any]], hunks: list[Hunk], *, indented: bool) -> None:
        self.rows = _widest_first(rows)
        removed = _removed_lines(hunks) if indented else {}
        # Each row's extent on the old side, with the row: `owners` reads them
        self.extents = _widest_first(
            [
                {
                    "start_line": _decorated_start(_span(r)[0], removed),
                    "end_line": _span(r)[1],
                    "row": r,
                }
                for r in rows
            ]
        )
        self.covered = cr.merge_ranges(_span(e) for e in self.extents)
        self.indented = indented
        self.parents = _parents(self.rows)
        self.starts = {_span(r)[0]: r for r in self.rows}
        self.ends = {_span(r)[1]: r for r in self.rows}
        gaps = sorted({ins.after for h in hunks for ins in h.inserted})
        self.holders = _innermost(self.rows, gaps, gap=True)
        # Rows by bare name in line order, with their start lines: a hunk header names a
        # definition, and the nearest one above the hunk is found by bisection.
        self.named: dict[str, tuple[list[int], list[dict[str, Any]]]] = {}
        for r in sorted(self.rows, key=lambda r: _span(r)[0]):
            starts, same = self.named.setdefault(_bare(str(r["qualified_name"])), ([], []))
            starts.append(_span(r)[0])
            same.append(r)

    def owners(self, lines: list[int]) -> dict[int, dict[str, Any]]:
        """The innermost row whose old-side extent holds each of `lines` (sorted)."""
        return {n: e["row"] for n, e in _innermost(self.extents, lines).items()}

    def inserted_in(self, ins: Insertion) -> dict[str, Any] | None:
        """The definition an insertion edits. It sits between two old lines and is inside
        the innermost definition that holds both. The added text can say more: decorators
        edit the definition that starts below them, and in an indented language a run as
        deep as the line above continues the definition that line ends. Text added
        directly above a definition is otherwise a new one, which the index does not hold.
        A shallower run after a definition's last line is not placed: a row carries no
        column, so the run may be that definition's (a statement after its last nested
        block) or an outer one's (a method appended to a class that ends on the same
        line), and it counts as a changed line in no definition."""
        if ins.decorates and ins.after + 1 in self.starts:
            return self.starts[ins.after + 1]
        if self.indented and ins.continues and ins.after in self.ends:
            return self.ends[ins.after]
        return self.holders.get(ins.after)

    def around(self, blocks: list[Block]) -> dict[int, dict[str, Any] | None]:
        """By the first new line of each run (`Block.new`), the innermost definition that
        holds the run's old lines and the old line on each side of it (`after` and the line
        below the last it removes): a run there is inside that definition on both sides of
        the diff. None when no definition holds both lines. The upper line's innermost row
        is found by bisection, once for the file, and the innermost that holds both is the
        nearest row around it that reaches the lower line (`parents`). Where indentation is
        the block structure a class ends at its last line, with no line that closes it, so
        a run below a class that ends before the lower line (at the upper line or in the
        lines the run replaces) may continue that class: None there too, since the new
        side holds no class to say."""
        bounds = {b.new: (b.after, b.after + len(b.removed) + 1) for b in blocks}
        inner = _innermost(self.rows, sorted({top for top, _ in bounds.values()}))
        out: dict[int, dict[str, Any] | None] = {}
        for key, (top, below) in bounds.items():
            row = inner.get(top)
            while row is not None and _span(row)[1] < below:
                if self.indented and str(row.get("kind")) == "class":
                    row = None
                    break
                row = self.parents.get(id(row))
            out[key] = row
        return out

    def holds(self, hunk: Hunk) -> bool:
        """Whether a changed line of the hunk sits in a definition."""
        for a, b in hunk.removed:
            i = bisect_left(self.covered, (a, 0))
            if (i < len(self.covered) and self.covered[i][0] <= b) or (
                i and self.covered[i - 1][1] >= a
            ):
                return True
        return any(self.inserted_in(ins) is not None for ins in hunk.inserted)

    def header_row(self, hunk: Hunk) -> dict[str, Any] | None:
        """The definition a hunk's header names, for a hunk whose lines sit in none: the
        nearest same-named row above the hunk, and only one the index holds no body extent
        for, where line numbers cannot tell."""
        first = min([a for a, _ in hunk.removed] + [ins.after for ins in hunk.inserted], default=0)
        starts, same = self.named.get(_bare(hunk.name), ([], []))
        for r in reversed(same[: bisect_right(starts, first)]):
            if _name_matches(str(r["qualified_name"]), hunk.name):
                return r if _span(r)[0] == _span(r)[1] else None
        return None

    def edited(
        self, hunks: list[Hunk], placed: _Placed | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """(the rows the hunks edit, the changed lines the old side places in none, which
        code.test_gate counts; `place_lines` places each side's lines). The edited
        definition is the innermost one whose span holds a changed line. The removed
        ranges are merged before the walk, so its cost follows the file's extent and not
        what the hunk headers claim. With the file's new side read (`placed`), a line a
        hunk adds edits the definition row the function that holds it there pairs with,
        and a line of a function the index holds none of edits nothing. Without it, and
        for a hunk sent without its lines, a run it adds edits the definition
        `inserted_in` reads off the old side. A run with a line the new side places on no
        row (a member, a decorator or a method added in a class body) still edits the
        class `inserted_in` names (`_classes_of`), as code.test_gate reads it. With
        `placed`, the count holds only the removed lines in no definition and the runs of
        hunks sent without their lines, and nothing reads it."""
        removed = cr.merge_ranges(r for h in hunks for r in h.removed)
        inside = _clip(removed, self.covered)
        lines = [n for a, b in inside for n in range(a, b + 1)]
        out = {str(r["symbol_id"]): r for r in self.owners(lines).values()}
        unmapped = cr.lines_in(removed) - len(lines)
        guessed = [h for h in hunks if placed is None or not h.blocks]
        for ins in dict.fromkeys(ins for h in guessed for ins in h.inserted):
            row = self.inserted_in(ins)
            if row is None:
                unmapped += 1
            else:
                out[str(row["symbol_id"])] = row
        if placed is not None:
            added = [n for n, _ in _added_lines(hunks)]
            seeds = placed.seeds(added)
            by_id = {str(r["symbol_id"]): r for r in self.rows}
            unplaced: set[int] = set()
            for n in added:
                row = by_id.get(seeds.get(n, ""))
                if row is None:
                    unplaced.add(n)
                else:
                    out[str(row["symbol_id"])] = row
            out.update((str(r["symbol_id"]), r) for r in self._classes_of(hunks, unplaced))
        return list(out.values()), unmapped

    def _classes_of(self, hunks: list[Hunk], unplaced: set[int]) -> list[dict[str, Any]]:
        """The class rows `inserted_in` names for the runs the hunks insert that hold a
        line of `unplaced` (new lines no definition row of the new side holds)."""
        out: list[dict[str, Any]] = []
        for h in hunks:
            runs = {b.after: b for b in h.blocks if not b.removed}
            for ins in h.inserted:
                b = runs.get(ins.after)
                if b is None or unplaced.isdisjoint(range(b.new, b.new + len(b.added))):
                    continue
                row = self.inserted_in(ins)
                if row is not None and str(row.get("kind")) == "class":
                    out.append(row)
        return out


def _touched_rows_for_diff(
    symbol_rows: list[dict[str, Any]],
    changes: dict[str, list[Hunk]],
    *,
    new_side: NewSide | None = None,
) -> tuple[list[dict[str, Any]], list[str], int]:
    """(the touched definition rows in seed order, the ids the walk seeds, the changed
    lines the old side places in no definition, counted in the files `symbol_rows` has a
    row of: code.test_gate's count, where `place_lines` places each side's; in a file
    `new_side` holds, only the removed lines and the runs of hunks sent without their
    lines, which code.impact drops). A file with hunks touches the definitions its
    changed lines sit in, a line it adds on the diff's `new_side` where that was read
    (`_FileSpans.edited`); a file without hunks (files-only shape) touches every function
    in it. `symbol_rows` is one row per definition, as `functions_for_paths` returns
    them: it folds the two tiers' rows of a definition into one where their spans
    coincide, and that row carries every tier's id (`tier_ids`). Rows that share a name
    and sit apart are different definitions (a property's getter and setter, the arms of
    a conditional definition), and a changed line touches the one it sits in. Pure, so
    the diff shape's seed rule is testable without a repo."""
    by_path: dict[str, list[dict[str, Any]]] = {}
    for r in symbol_rows:
        by_path.setdefault(str(r["path"]), []).append(r)
    touched_rows: list[dict[str, Any]] = []
    unmapped = 0
    for p, rows in by_path.items():
        hunks = changes.get(p)
        if not hunks:
            touched_rows += [{**r, "via": "file"} for r in rows if str(r.get("kind")) != "class"]
            continue
        spans = _FileSpans(rows, hunks, indented=lang_for_path(p) == "python")
        by_lines: list[Hunk] = []
        for hunk in hunks:
            named = spans.header_row(hunk) if hunk.name and not spans.holds(hunk) else None
            if named is not None:
                touched_rows.append({**named, "via": "header"})
            else:
                by_lines.append(hunk)
        placed = (
            _Placed(new_side[p], hunks, python=spans.indented)
            if new_side is not None and p in new_side
            else None
        )
        found, missed = spans.edited(by_lines, placed)
        unmapped += missed
        touched_rows += [{**r, "via": "hunk"} for r in found]
    # One row per definition, named by a header or a line. The walk seeds every id it
    # carries: parser-tier edges point at the parser-tier id, and a definition seeded by
    # its compiler id alone would lose the callers only the parser saw.
    kept: dict[tuple[str, str], dict[str, Any]] = {}
    for r in touched_rows:
        kept.setdefault((str(r["path"]), str(r["symbol_id"])), r)
    # Deterministic, explainable order: the definitions a changed line sits in, then the
    # ones only a hunk header names, then whole-file seeds.
    out = sorted(kept.values(), key=_touched_rank)
    ids = (str(sid) for r in out for sid in r.get("tier_ids") or [r["symbol_id"]])
    return out, list(dict.fromkeys(ids)), unmapped


def _touched_rank(r: dict[str, Any]) -> tuple[int, str, int]:
    """A touched row's place in the order `_touched_rows_for_diff` returns, with the
    functions an open PR adds (`added`) last, as code.impact lists them."""
    return (
        {"hunk": 0, "header": 1, "file": 2, "added": 3}[r["via"]],
        str(r["path"]),
        int(r["start_line"] or 0),
    )


def touched_by_diff(
    definitions: list[dict[str, Any]],
    changes: dict[str, list[Hunk]],
    *,
    new_side: NewSide | None = None,
    added: list[dict[str, Any]] | None = None,
    placing: bool = True,
    held: Collection[str] = (),
    signatures: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[tuple[int, int, Side]]]]:
    """(the definitions a diff touches, which seed code.impact's walk and are the subjects
    of its claims; the ones code.test_gate reads, every class a changed line of a body
    sits in included, as code.test_gate reads them itself; the changed lines placed on no
    definition, `Placement.unmapped`, empty when every line is placed). A function is
    touched by a line it holds (`_touched_rows_for_diff`), a class or a function by a
    member line or a C++ prototype placed on it (`place_lines`); a class that holds only
    lines that stay changes in no definition is the test gate's alone. A `struct` row is read by
    `place_lines` alone, and so are the functions an open PR adds (`added`). With
    `placing` off (the rows of the diff's files were not all read) no line is placed; no
    line of a file in `held` is placed, and no line is placed on a held file's rows.
    `signatures` are `place_lines`'."""
    rows = [r for r in definitions if str(r.get("kind")) != "struct"]
    gate, _, _ = _touched_rows_for_diff(rows, changes, new_side=new_side)
    placement = place_lines(
        definitions,
        changes,
        new_side=new_side,
        added_functions=added,
        placing=placing,
        held=held,
        signatures=signatures,
    )
    placed = {(str(r["path"]), str(r["symbol_id"])) for r in placement.rows}
    seeds = [
        r
        for r in gate
        if str(r.get("kind")) != "class" or (str(r["path"]), str(r["symbol_id"])) in placed
    ]
    in_gate = {(str(r["path"]), str(r["symbol_id"])) for r in gate}
    seeds += [
        {**r, "via": r.get("via", "hunk")}
        for r in placement.rows
        if (str(r["path"]), str(r["symbol_id"])) not in in_gate
    ]
    return sorted(seeds, key=_touched_rank), gate, placement.unmapped


class Placement(NamedTuple):
    """Where `place_lines` puts a diff's changed lines outside every function."""

    # Per source file, the changed lines placed on no definition, as `(first, last, side)`.
    unmapped: dict[str, list[tuple[int, int, Side]]]
    # The definition rows a line outside every function is placed on: the class whose
    # body holds a member line, and the function a C++ prototype declares.
    rows: list[dict[str, Any]]


class _SideText(NamedTuple):
    """One side of a file's diff as `_place_member` reads it."""

    # the side's changed lines by number
    lines: dict[int, str]
    # the lines a macro or a statement above continues, and those that start a run the
    # hunk shows no line above
    continued: frozenset[int]
    unseen: frozenset[int]
    # by the first line of each run, the context line above the run
    above: dict[int, str]
    # by each added line, the prototypes its run replaces by the name they declare
    # (`_replaced`)
    replaces: dict[int, dict[str, list[str]]]


class _Loose(NamedTuple):
    """A changed line range outside every function, the class that holds it (None at file
    scope) and whether `_place_member` may place it."""

    lines: tuple[int, int, Side]
    holder: dict[str, Any] | None
    placeable: bool


def place_lines(
    definitions: list[dict[str, Any]],
    changes: dict[str, list[Hunk]],
    *,
    new_side: NewSide | None = None,
    added_functions: list[dict[str, Any]] | None = None,
    placing: bool = True,
    held: Collection[str] = (),
    signatures: dict[str, str] | None = None,
) -> Placement:
    """Per source file, the changed lines that are not inert (`inert_lines`) and sit in no
    function, each placed on its own side: a line the diff removes or replaces against
    the definitions the index holds (`definitions`, the old side), a line it adds against
    the functions of `new_side`, where no definition row says anything. Each is a range
    `(first, last, side)`: old-side lines (`removed`), new-side lines (`added`), or the
    old line a run added by a hunk sent without its lines follows (`(after, after,
    "inserted")`), which no line places. Outside every definition, in a class body, in a
    file with no definition row, or added where the new side holds no function, where
    its innermost function pairs with no definition row, or where the new side was not
    read, a line is in none; a Python definition holds the decorators the diff removes
    or adds directly above it (`_decorated_start`). A line a hunk removes counts too when
    the hunk's header credits it to a definition the index holds no body extent for: no
    line number says the definition holds it. A hunk sent without its lines that replaces
    lines adds the lines of its header's new range, which nothing places. A line the diff
    carries no text of is never inert.

    A line outside every function is placed on a definition instead where the language
    says which (`_place_member`): a member line of a class body on the class, and a C++
    prototype on the function it declares as well. Those rows are `rows`.

    Any line left makes code.impact's `unmapped_changes`, and its touched functions a
    floor; code.test_gate counts its own from `_touched_rows_for_diff`, where a line of a
    class body touches the class. A test file's lines are not counted: its functions are
    leaves of the graph. Lines outside every definition are walked as ranges, the
    definitions that hold the rest are found once per file and the lines the diff adds by
    bisection, so the cost follows the file's extent and the diff's lines, not what the
    hunk headers claim.

    A C++ `struct` row in `definitions` is read only here, as a scope no claim is read
    for: a line its body holds, at file scope or in a class, is placed on nothing. The
    functions an open PR adds (`added_functions`, its overlay's) are what a prototype the
    PR adds with them declares: one is placed on them as on a definition the index holds.
    A prototype is placed by its parameter types, read off a row's `signature`, or off
    the parser tier's of the same definition (`signatures`, by the parser row's id in the
    row's `tier_ids`): a compiler-tier row's signature names no parameter. With `placing`
    off no member line or prototype is placed; no line of a file in `held` is placed, and
    while any file is held no prototype is placed: a held file may lack a row the running
    parser writes, which would keep the prototype unplaced."""
    by_path: dict[str, list[dict[str, Any]]] = {}
    structs: dict[str, list[dict[str, Any]]] = {}
    for r in definitions:
        into = structs if str(r.get("kind")) == "struct" else by_path
        into.setdefault(str(r["path"]), []).append(r)
    functions = (
        None
        if held
        else _Functions(
            [*(r for rs in by_path.values() for r in rs), *(added_functions or [])],
            [r for rs in structs.values() for r in rs],
            signatures or {},
        )
    )
    out: dict[str, list[tuple[int, int, Side]]] = {}
    # by (path, symbol_id): an id names no file, so two files' rows of one name share it
    placed: dict[tuple[str, str], dict[str, Any]] = {}
    for p, hunks in changes.items():
        if not hunks or not is_graphed_path(p) or is_test_path(p):
            continue
        spans = _FileSpans(by_path.get(p, []), hunks, indented=lang_for_path(p) == "python")
        seeds = (
            _Placed(new_side[p], hunks, python=spans.indented).seeds(
                [n for n, _ in _added_lines(hunks)]
            )
            if new_side is not None and p in new_side
            else None
        )
        text = _removed_lines(hunks)
        added = dict(_added_lines(hunks))
        keys = sorted(text)
        cont_old, unseen_old, above_old = _run_context(hunks, removed=True)
        inert_old = inert_lines(text, p, continued=cont_old, unseen=unseen_old)
        cont_new, unseen_new, above_new = _run_context(hunks, removed=False)
        inert_new = inert_lines(added, p, continued=cont_new, unseen=unseen_new)
        missed: list[tuple[int, int, Side]] = []
        by_lines: list[Hunk] = []
        for hunk in hunks:
            named = spans.header_row(hunk) if hunk.name and not spans.holds(hunk) else None
            if named is None:
                by_lines.append(hunk)
                continue
            missed += _changed(list(hunk.removed), keys, inert_old)
            missed += _added(hunk, seeds, inert_new)
        removed = cr.merge_ranges(r for h in by_lines for r in h.removed)
        inside = _clip(removed, spans.covered)
        loose = [
            _Loose(m, None, True) for m in _changed(_outside(removed, inside), keys, inert_old)
        ]
        lines = [n for a, b in inside for n in range(a, b + 1)]
        owners = spans.owners(lines)
        loose += [
            _Loose((n, n, "removed"), owners[n], True)
            for n in lines
            if str(owners[n].get("kind")) == "class" and n not in inert_old
        ]
        # A line no function holds on the new side sits where its run sits on the old side
        # (`around`); a line of a function that pairs with no row stays a change, and so
        # does one of a side nobody read
        around = spans.around([b for h in by_lines for b in h.blocks if b.added])
        run_of = {b.new + k: b.new for h in by_lines for b in h.blocks for k in range(len(b.added))}
        replaces: dict[int, dict[str, list[str]]] = {}
        for h in hunks:
            for b in h.blocks:
                replaced = _replaced(b)
                for k in range(len(b.added)):
                    replaces[b.new + k] = replaced
        for hunk in by_lines:
            loose += [
                _Loose(m, around[run_of[m[0]]], True)
                if seeds is not None and hunk.blocks and m[0] not in seeds
                else _Loose(m, None, False)
                for m in _added(hunk, seeds, inert_new)
            ]
        if p in structs:
            loose = _outside_structs(loose, structs[p], hunks, by_lines, run_of)
        # an `inserted` line (a hunk sent without its lines) is never placeable
        context = {
            "removed": _SideText(text, cont_old, unseen_old, above_old, {}),
            "added": _SideText(added, cont_new, unseen_new, above_new, replaces),
        }
        for item in loose:
            first, last, side = item.lines
            rows = (
                _place_member(first, item.holder, p, functions, context[side])
                if placing and p not in held and item.placeable and first == last
                else []
            )
            if rows:
                placed.update(((str(r["path"]), str(r["symbol_id"])), r) for r in rows)
            else:
                missed.append(item.lines)
        if missed:
            out[p] = missed
    return Placement(out, list(placed.values()))


class _Run(NamedTuple):
    """A run of changed lines with a line `place_lines` placed on no definition."""

    # the line it is named by: its first old line, or its first new line for a run that
    # only adds lines
    line: int
    # the old lines it replaces, None for a run that only adds lines
    old: cr.Range | None
    # the old line it follows
    after: int
    # the lines it adds as the hunk shows them, none for a hunk sent without its lines
    added: tuple[str, ...] = ()


def unplaced_runs(
    unmapped: dict[str, list[tuple[int, int, Side]]],
    changes: dict[str, list[Hunk]],
    *,
    definitions: Iterable[dict[str, Any]] = (),
    touched: Iterable[dict[str, Any]] = (),
    new_side: Collection[str] = (),
) -> list[tuple[str, int]]:
    """`(path, line)` of each run of changed lines that holds a line `place_lines` placed
    on no definition (`unmapped`), once, in path and line order: a run that replaces lines
    by its first old line, one that only adds lines by its first new line. A file not in
    `new_side` has none of its added lines placed, so there a run is listed only when no
    `touched` definition of `definitions` holds it (`_held`)."""
    touched_ids = {(str(r["path"]), str(r["symbol_id"])) for r in touched}
    touched_by_path: dict[str, list[dict[str, Any]]] = {}
    for r in definitions:
        if (str(r["path"]), str(r["symbol_id"])) in touched_ids:
            touched_by_path.setdefault(str(r["path"]), []).append(r)
    out: list[tuple[str, int]] = []
    for p, lines in unmapped.items():
        hunks = changes.get(p, [])
        runs = _unmapped_runs(hunks, lines)
        if p not in new_side:
            lang = lang_for_path(p)
            covered = _FileSpans(
                touched_by_path.get(p, []), hunks, indented=lang == "python"
            ).covered
            shown = {n: t for h in hunks for n, t in h.old_lines}
            runs = [r for r in runs if not _held(r, covered, shown, lang)]
        out += [(p, r.line) for r in runs]
    return sorted(out)


def _unmapped_runs(hunks: list[Hunk], lines: list[tuple[int, int, Side]]) -> list[_Run]:
    """The runs of one file's `hunks` that hold a line of `lines`, its `place_lines`
    ranges, which never cross a run."""
    old = cr.merge_ranges((a, b) for a, b, side in lines if side == "removed")
    new = cr.merge_ranges((a, b) for a, b, side in lines if side == "added")
    after = {a for a, _, side in lines if side == "inserted"}
    out: list[_Run] = []
    for h in hunks:
        if not h.blocks:  # one run: the old range it replaces or the line it follows
            first, count = h.new
            span = h.removed[0] if h.removed else None
            above = span[0] - 1 if span else h.inserted[0].after
            if (_meets(old, *span) if span else above in after) or (
                count > 0 and _meets(new, first, first + count - 1)
            ):
                out.append(_Run(span[0] if span else first, span, above))
            continue
        for b in h.blocks:
            span = (b.after + 1, b.after + len(b.removed)) if b.removed else None
            if (span and _meets(old, *span)) or (
                b.added and _meets(new, b.new, b.new + len(b.added) - 1)
            ):
                out.append(_Run(span[0] if span else b.new, span, b.after, b.added))
    return out


def _meets(marked: list[cr.Range], a: int, b: int) -> bool:
    """Whether `marked` (sorted, disjoint) holds a line of `a` to `b`."""
    i = bisect_left(marked, a, key=lambda r: r[1])
    return i < len(marked) and marked[i][0] <= b


def _held(run: _Run, covered: list[cr.Range], shown: dict[int, str], lang: str) -> bool:
    """Whether a touched definition's old extent (`covered`) holds `run`, read with no new
    side: its first old line for a run that replaces lines, else the old line it follows or
    the last one above it past blank lines (`shown`), unless it is a new top-level
    statement (`_new_statement`). `    return 1` added after a touched function's last line
    is held, `X = 1` there is not."""
    if run.old is not None:
        return _meets(covered, run.old[0], run.old[0])
    if _new_statement(run.added, lang):
        return False
    top = run.after
    while top in shown and is_blank(shown[top]):
        top -= 1
    return _meets(covered, top, run.after)


def _new_statement(added: tuple[str, ...], lang: str) -> bool:
    """Whether the first of `added` that is neither blank nor a comment starts at column 0
    and is no closing bracket: `X = 1` is a new top-level statement, `    return 1` and a
    C++ `}` are not."""
    comment = ("//", "/*", "*") if lang == "cpp" else ("#",)
    for t in added:
        s = t.strip(_ASCII_SPACE)
        if s and not s.startswith(comment):
            return t[0] not in _ASCII_SPACE and s[0] not in ")]}"
    return False


def _outside_structs(
    loose: list[_Loose],
    structs: list[dict[str, Any]],
    hunks: list[Hunk],
    by_lines: list[Hunk],
    run_of: dict[int, int],
) -> list[_Loose]:
    """`loose` with each line a struct's body holds inside its holder (or at file scope)
    made unplaceable: the struct is the scope it declares in, and no row of it is read.
    A removed line is held by the struct whose old extent holds it, an added one by the
    struct that holds its run's old lines on both sides (`_FileSpans.around`)."""
    spans = _FileSpans(structs, hunks, indented=False)
    old = spans.owners(
        sorted({x.lines[0] for x in loose if x.placeable and x.lines[2] == "removed"})
    )
    new = spans.around([b for h in by_lines for b in h.blocks if b.added])

    def in_struct(x: _Loose) -> bool:
        first, _, side = x.lines
        s = old.get(first) if side == "removed" else new.get(run_of.get(first, -1))
        if s is None:
            return False
        h = x.holder
        return h is None or _span(h)[0] <= _span(s)[0] <= _span(s)[1] <= _span(h)[1]

    return [x._replace(placeable=x.placeable and not in_struct(x)) for x in loose]


def _place_member(
    n: int,
    holder: dict[str, Any] | None,
    path: str,
    functions: _Functions | None,
    side: _SideText,
) -> list[dict[str, Any]]:
    """The definition rows changed line `n` of one side outside every function is placed
    on, none when it stays a change in no definition. `side` holds the side's changed lines
    and, by the first line of each run, the context line above the run. A line a macro or a
    statement continues (`_CONTINUES`: the line above it on its side, or the context line
    above its run, `continued`), or that starts a run the hunk shows no line above
    (`unseen`), is never placed: it may be a macro's body or another line's end. A Python
    line is read by `_python_member_line`, a C++ line of a class body by `_place_in_class`
    and one at file scope (`holder` None) by `_place_at_file_scope`; a shell script has no
    class and no prototype, so its lines are placed on nothing."""
    lang = lang_for_path(path)
    lines, continued, unseen, above, replaces = side
    t = lines.get(n)
    if t is None or n in continued or n in unseen or lang not in ("cpp", "python"):
        return []
    prev = lines.get(n - 1, above.get(n, ""))
    if prev.rstrip().endswith(_CONTINUES):
        return []
    cls = holder if holder is not None and str(holder.get("kind")) == "class" else None
    if lang == "python":
        # a class body is one indented scope: a module line is placed on nothing
        return [cls] if cls is not None and _python_member_line(t, prev) else []
    if not _ends_declaration(prev):
        return []
    replaced = replaces.get(n, {})
    if cls is not None:
        return _place_in_class(t, cls, functions, replaced)
    if holder is not None:
        return []
    return _place_at_file_scope(t, path, functions, replaced)


def _place_in_class(
    text: str, cls: dict[str, Any], functions: _Functions | None, replaced: dict[str, list[str]]
) -> list[dict[str, Any]]:
    """A C++ member line of a class body (`cpp_members.member_line`) is placed on the class,
    and a prototype there also on the function it declares (`cpp_members.declared_name`):
    the definitions of the diff's files whose qualified name is the class's and the
    prototype's, of its parameter types (`_signatures`). A prototype of a function they do
    not hold stays a change, and so does every prototype while a file is held (`functions`
    None)."""
    owner = _parts(str(cls["qualified_name"]))
    if not member_line(text, owner=owner[-1]):
        return []
    name = declared_name(text, in_class=True)
    if not name:
        # a line naming a function it is not read as the prototype of (a default written
        # with braces) may declare one: the class's claim alone does not decide it
        return [] if names_call(text) else [cls]
    if functions is None:
        return []
    # a prototype changes what calls of its function do (a default, a parameter): the
    # class's claim decides it only with the function's
    declared = [
        r
        for types in _signatures(text, name, replaced, in_class=True)
        for r in functions.method_rows([*owner, name], types)
    ]
    return [cls, *declared] if declared and not functions.nested(owner, name) else []


def _place_at_file_scope(
    text: str, path: str, functions: _Functions | None, replaced: dict[str, list[str]]
) -> list[dict[str, Any]]:
    """A C++ prototype at file scope is placed on the free function of its name
    (`_Functions.free_rows`) in the diff's files that sits in the same file or one of the
    same stem (`widget.h` and `widget.cpp`), or that is a registration function
    (`is_registration_caller`, often declared beside the call that runs it), when they share
    one qualified name: a prototype outside a class declares no method. A test file's
    definitions are never one: a test does not define what the code under test declares. It
    is placed on the definitions of its parameter types (`_signatures`). Any other
    file-scope line stays a change, as every one does while a file is held (`functions`
    None)."""
    if functions is None or not member_line(text):
        return []
    name = declared_name(text, in_class=False)
    if not name:
        return []
    stem = _stem(path)
    registration = is_registration_caller(name)
    return [
        r
        for types in _signatures(text, name, replaced, in_class=False)
        for r in functions.free_rows(
            name, types, lambda p: registration or _same_unit(p, path, stem)
        )
    ]


def _replaced(block: Block) -> dict[str, list[str]]:
    """The prototypes a run replaces, by the name they declare: those of a name the run
    removes as many of as it adds, counted in the run whatever class they sit in (a line
    is placed only on a method of its own class all the same). A run that removes
    `f(int)` and adds it back with another overload of `f` declared beside it
    (`f(long);`) replaces none, so the new overload is not read as the one it removes."""
    removed, added = _prototypes(block.removed), _prototypes(block.added)
    return {n: lines for n, lines in removed.items() if len(lines) == len(added.get(n, []))}


def _prototypes(lines: tuple[str, ...]) -> dict[str, list[str]]:
    """The lines of `lines` that read as prototypes (`cpp_members.declared_name`), by the
    name each declares."""
    out: dict[str, list[str]] = {}
    for line in lines:
        name = declared_name(line, in_class=True)
        if name:
            out.setdefault(name, []).append(line)
    return out


def _signatures(
    text: str, name: str, replaced: dict[str, list[str]], *, in_class: bool
) -> set[tuple[str, ...]]:
    """The parameter types of the function a prototype of `name` declares: its own
    (`cpp_members.parameter_types`), and those of each prototype of `name` its run
    replaces (`replaced`), as a changed signature does. The index holds the old side's
    definitions, so `resize(int w, int h);` replacing `resize(int w);` declares the
    `resize(int)` the index holds, while a prototype whose types match no definition
    the diff's files hold declares another overload, which no claim about this one
    decides."""
    own = [text, *(r for r in replaced.get(name, []) if declared_name(r, in_class=in_class))]
    return {t for t in map(parameter_types, own) if t is not None}


# A Python attribute (`retries = 3`, `name: str`, `limit: int = 4`), whose name is no
# keyword (`try:  # why`, `else: x = 1`), and a line that starts with a string, as a
# docstring does.
_PY_ATTRIBUTE = re.compile(
    r"\s*(?!(?:if|elif|else|try|except|finally|for|while|with|match|case|async|def|class"
    r"|return|yield|raise|lambda|del|assert|global|nonlocal|pass|import|from|await)\b)"
    r"[A-Za-z_]\w*\s*(?::[^=]|=(?!=))"
)
_PY_STRING = re.compile(r"\s*[rRbBuUfF]{0,2}[\"']")
# A class head whole on its line, which a docstring sits right below.
_PY_CLASS_HEAD = re.compile(r"\s*class\s+\w+\s*(?:\[[^\[\]]*\])?\s*(?:\([^()]*\))?\s*:$")


def _python_member_line(text: str, prev: str) -> bool:
    """Whether a changed line of a Python class body, outside every method, is an
    attribute or a docstring line of the class: shaped as one (`_PY_ATTRIBUTE`, or
    `_PY_STRING` right below the class's head, `_PY_CLASS_HEAD`), with an even
    count of each triple quote (an odd one opens or closes a string around unchanged
    lines), that leaves no bracket open or closes one it did not open and does not end
    with `,`, below a line (`prev`) of code that does neither: a line inside a
    decorator's or a call's arguments is the definition's below it, or an expression's,
    not a member. Below a blank or comment line the brackets open above it are not
    known, so no line there is placed. A `def`, `class` or compound statement head, a
    decorator and a `return` line are not shaped as either."""
    if text.count('"""') % 2 or text.count("'''") % 2:
        return False
    p = _py_code(prev)
    if p is None:
        return False
    if _PY_STRING.match(text) is not None:
        # a docstring sits right below the class's head; a string line below another
        # line ending with `:` (a dict key, an `if`) is a value's or an argument's
        return _PY_CLASS_HEAD.match(p) is not None and _closed(text)
    if _PY_ATTRIBUTE.match(text) is None:
        return False
    return p != "" and _closed(text) and _closed(p)


# A Python string literal on one line, whose text (a `#`, a bracket) is no code.
_PY_LITERAL = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'")


def _py_code(line: str) -> str | None:
    """A Python line's code: its string literals emptied and its comment dropped. None
    when a quote is left open, as in a line of a string that spans lines, whose code is
    not known."""
    code = _PY_LITERAL.sub('""', line)
    code = code.split("#", 1)[0].rstrip()
    return None if any(q in code.replace('""', "") for q in "\"'") else code


def _closed(line: str) -> bool:
    """Whether a Python line, its strings and comment dropped (`_py_code`), leaves no
    bracket open, closes none it did not open and does not end with `,`, which continues
    a bracketed list."""
    code = _py_code(line)
    if code is None:
        return False
    depth = 0
    for c in code:
        depth += {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}.get(c, 0)
        if depth < 0:
            return False
    return depth == 0 and not code.endswith(",")


def _ends_declaration(prev: str) -> bool:
    """Whether a C++ line, the one above a changed line, leaves nothing for the changed
    line to continue: it ends a declaration or a scope's head (`;`, `{`, `}`, `:`), or is
    blank or a comment. A `virtual` or a `template <...>` alone on the line above makes
    the changed line part of what it starts."""
    s = prev.split("//", 1)[0].strip()
    return s == "" or s.startswith(("*", "/*")) or s.endswith((";", "{", "}", ":", "*/"))


def _parts(qualified: str) -> list[str]:
    """A qualified name's `::` parts, its parameters dropped."""
    return qualified.split("(", 1)[0].strip().split("::")


class _Functions:
    """The function rows of the diff's files outside tests and anonymous namespaces (no
    header declares a function of one), by the last part of their qualified name, built
    once for a diff: a prototype is placed on one of them."""

    def __init__(
        self,
        definitions: list[dict[str, Any]],
        scopes: list[dict[str, Any]],
        signatures: dict[str, str],
    ) -> None:
        self.by_name: dict[str, list[dict[str, Any]]] = {}
        self.signatures = signatures
        # the classes and structs a function may be a method of, outside tests as the
        # functions are: a test's scopes say nothing of the code under test
        self.classes = {
            str(r["qualified_name"])
            for r in [*definitions, *scopes]
            if str(r.get("kind")) in ("class", "struct") and not is_test_path(str(r["path"]))
        }
        # the scopes the index shows to be namespaces: one that holds a class or a struct
        # and is none itself, nor sits in one. A scope nothing shows either way may be a
        # class whose row sits in a file outside the diff.
        self.namespaces: set[str] = set()
        for c in self.classes:
            q = c.split("::")[:-1]
            for k in range(1, len(q) + 1):
                scope = "::".join(q[:k])
                if scope in self.classes:
                    break
                self.namespaces.add(scope)
        for r in definitions:
            if (
                str(r.get("kind")) != "class"
                and not is_test_path(str(r["path"]))
                and "$anonymous_namespace" not in str(r["qualified_name"])
            ):
                self.by_name.setdefault(_parts(str(r["qualified_name"]))[-1], []).append(r)

    def _free(self, r: dict[str, Any]) -> bool:
        """Whether a function row is known to be a free function: at global scope, or in
        a scope the index shows to be a namespace (`namespaces`). `ui::Widget::draw` with
        no row of `ui::Widget` in the diff's files is no free function, and neither is
        `ui::Pool::Options::reset`, whose `ui::Pool` is a class."""
        q = _parts(str(r["qualified_name"]))[:-1]
        return not q or "::".join(q) in self.namespaces

    def nested(self, owner: list[str], name: str) -> bool:
        """Whether a function `name` sits in a scope inside class `owner` (a nested class
        or struct, whose own row may sit outside the diff's files): a prototype of that
        name in the class's body may declare it rather than the class's own."""
        return any(
            len(q) > len(owner) + 1 and q[: len(owner)] == owner
            for q in (_parts(str(r["qualified_name"])) for r in self.by_name.get(name, []))
        )

    def method_rows(self, parts: list[str], types: tuple[str, ...]) -> list[dict[str, Any]]:
        """The rows whose qualified name is `parts` and whose parameter types are `types`
        (`cpp_members.parameter_types`): the method a prototype declares, not another
        overload of its name, whose claim says nothing of this one."""
        rows = self.by_name.get(parts[-1], [])
        return [
            r for r in rows if _parts(str(r["qualified_name"])) == parts and self.types(r) == types
        ]

    def free_rows(
        self, name: str, types: tuple[str, ...], path_ok: Callable[[str], bool]
    ) -> list[dict[str, Any]]:
        """The free functions (`_free`) named `name` in files `path_ok` accepts, when they
        share one qualified name, of parameter types `types`, else none. None either when
        those files also define a function of the name that is not known to be free: the
        line may be a class body's prototype whose class has no row (a head the parser does
        not read), declaring that method."""
        named = [r for r in self.by_name.get(name, []) if path_ok(str(r["path"]))]
        rows = [r for r in named if self._free(r)]
        if len(rows) < len(named) or len({str(r["qualified_name"]) for r in rows}) != 1:
            return []
        return [r for r in rows if self.types(r) == types]

    def types(self, row: dict[str, Any]) -> tuple[str, ...] | None:
        """A function row's parameter types (`cpp_members.parameter_types`), read off the
        parser tier's signature of it (`signatures`, by the ids in its `tier_ids`), or off
        its own when no parser row is known: a parameter list."""
        parsed = {
            parameter_types(self.signatures[i])
            for i in row.get("tier_ids") or []
            if i in self.signatures
        }
        if parsed:
            return parsed.pop() if len(parsed) == 1 else None
        return parameter_types(str(row.get("signature") or ""))


def _same_unit(p: str, path: str, stem: str) -> bool:
    """Whether file `p` is of `path`'s stem in its directory: `src/ui/widget.cpp` for
    `src/ui/widget.h`, never a `widget.cpp` of another directory, which another
    namespace's function of the name may sit in."""
    return _stem(p) == stem and posixpath.dirname(p) == posixpath.dirname(path)


def _stem(path: str) -> str:
    """A file's name without its extension: `src/ui/widget.h` is `widget`."""
    return path.rsplit("/", 1)[-1].split(".", 1)[0]


def _run_context(
    hunks: list[Hunk], *, removed: bool
) -> tuple[frozenset[int], frozenset[int], dict[int, str]]:
    """(continued, unseen, above): the first line of each run of `hunks` on one side whose
    line above, as the hunk shows it, ends with `\\` or `??/` (`_CONTINUES`), of each run,
    other than one at the top of the file, the hunk shows no line above (a diff with no
    context), and by the first line of each run the line above it the hunk shows."""
    continued, unseen = set(), set()
    above: dict[int, str] = {}
    for h in hunks:
        for b in h.blocks:
            first = b.after + 1 if removed else b.new
            if not (b.removed if removed else b.added) or first <= 1:
                continue
            if b.above is None:
                unseen.add(first)
                continue
            above[first] = b.above
            if b.above.rstrip().endswith(_CONTINUES):
                continued.add(first)
    return frozenset(continued), frozenset(unseen), above


def _changed(
    ranges: list[cr.Range], keys: list[int], inert: set[int]
) -> list[tuple[int, int, Side]]:
    """The old-side lines of `ranges` that are not `inert`, as `removed` ranges: a range
    whose every line the diff carries (`keys`, in order) by its lines that are not inert,
    any other whole."""
    out: list[tuple[int, int, Side]] = []
    for a, b in ranges:
        held = keys[bisect_left(keys, a) : bisect_right(keys, b)]
        if len(held) < b - a + 1:
            out.append((a, b, "removed"))
            continue
        out += [(n, n, "removed") for n in held if n not in inert]
    return out


def _added(
    hunk: Hunk, seeds: dict[int, str] | None, inert: set[int]
) -> list[tuple[int, int, Side]]:
    """The lines `hunk` adds that are not `inert` and that no definition row of the new side
    holds (`seeds`, the seed of the innermost function that holds each; None when the new
    side was not read). For a hunk sent without its lines, the old line each run it adds
    follows, and the new range of one that replaces lines."""
    if not hunk.blocks:
        out: list[tuple[int, int, Side]] = [(i.after, i.after, "inserted") for i in hunk.inserted]
        first, count = hunk.new
        if hunk.removed and count:
            out.append((first, first + count - 1, "added"))
        return out
    return [
        (n, n, "added")
        for n, t in _added_lines([hunk])
        if n not in inert and not (seeds or {}).get(n)
    ]


def _outside(ranges: list[cr.Range], inside: list[cr.Range]) -> list[cr.Range]:
    """The parts of `ranges` not in `inside`, the parts of them `_clip` kept."""
    out: list[cr.Range] = []
    j = 0
    for a, b in ranges:
        at = a
        while j < len(inside) and inside[j][0] <= b:
            if inside[j][0] > at:
                out.append((at, inside[j][0] - 1))
            at = max(at, inside[j][1] + 1)
            j += 1
        if at <= b:
            out.append((at, b))
    return out
