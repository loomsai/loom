"""The diffs of a rename plan, written as `git diff --full-index` writes them so that
`git apply --3way` takes them; the pages a reply serves them in; and the shell lines
every reply ends with. Pure.

Edits never change a line count: each one swaps a name inside a line. Columns are bytes,
so a CRLF file keeps its `\\r` and the diff carries it through unchanged.
"""

from __future__ import annotations

import shlex
import sys
from collections.abc import Iterator, Sequence

from server.code.domain.rename.limits import FIRST_PAGE_MIN_TOKENS, PAGE_TOKENS
from server.code.domain.rename.plan import Edit, TargetInfo

# Applies a diff piped to it from any directory of the checkout.
APPLY_LINE = 'git -C "$(git rev-parse --show-toplevel)" apply --3way'
CONTEXT = 3  # lines around a change, as `git diff -U3`
_NO_NEWLINE = b"\\ No newline at end of file\n"
# git's C quoting of a path (quote.c): a letter escape where C has one, else octal.
_C_QUOTE = {i: f"\\{i:03o}" for i in (*range(0x20), 0x7F)} | {
    0x07: "\\a",
    0x08: "\\b",
    0x09: "\\t",
    0x0A: "\\n",
    0x0B: "\\v",
    0x0C: "\\f",
    0x0D: "\\r",
    0x22: '\\"',
    0x5C: "\\\\",
}


def _lines(src: bytes) -> tuple[list[bytes], bool]:
    """The file's lines without their `\\n`, and whether the last one had it: the empty
    piece after a final newline is no line."""
    lines = src.split(b"\n")
    eof_nl = src.endswith(b"\n")
    if eof_nl:
        lines.pop()
    return lines, eof_nl


def _edited(lines: list[bytes], edits: Sequence[Edit], old: str, path: str) -> dict[int, bytes]:
    """line -> its text after the edits. Each line's edits apply right to left, so the
    columns of the ones before stay true; each must cover exactly `old`."""
    token = old.encode()
    out: dict[int, bytes] = {}
    bound = (len(lines), sys.maxsize)  # each edit ends before the next one starts
    for line, col, end, rep in reversed(edits):
        in_order = line > 0 and col >= 0 and (line, end) <= bound
        text = out.get(line, lines[line - 1]) if in_order else b""
        # An `if`, never an assert: `python -O` would drop the check and corrupt the file.
        if not in_order or text[col:end] != token:
            raise ValueError(f"edit mismatch at {path}:{line}:{col}")
        out[line] = text[:col] + rep.encode() + text[end:]
        bound = (line, col)
    return out


def apply_edits(source: bytes, edits: Sequence[Edit], *, old: str, path: str) -> bytes:
    """`source` with every edit made. `edits` are sorted and do not overlap, and each
    covers the bytes of `old`; anything else raises ValueError."""
    lines, eof_nl = _lines(source)
    for line, text in _edited(lines, edits, old, path).items():
        lines[line - 1] = text
    return b"\n".join(lines) + (b"\n" if eof_nl else b"")


def quote_path(prefix: str, path: str) -> str:
    """`prefix + path` as git writes it in a diff header: C-quoted when it holds `"`, `\\`,
    a control character or DEL, and raw otherwise, non-ASCII included."""
    name = prefix + path
    quoted = name.translate(_C_QUOTE)
    return name if quoted == name else f'"{quoted}"'


def _hunks(changed: list[int]) -> list[tuple[int, int]]:
    """(first, last) changed line of each hunk: a gap of more than twice the context
    starts a new one, as `git diff` merges them."""
    out: list[tuple[int, int]] = []
    for n in changed:
        if out and n - out[-1][1] - 1 <= 2 * CONTEXT:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def _span(start: int, count: int) -> str:
    return str(start) if count == 1 else f"{start},{count}"


def _hunk(
    lines: list[bytes], new: dict[int, bytes], first: int, last: int, eof_nl: bool
) -> Iterator[bytes]:
    start, end = max(1, first - CONTEXT), min(len(lines), last + CONTEXT)
    span = _span(start, end - start + 1)
    yield f"@@ -{span} +{span} @@\n".encode()
    n = start
    while n <= end:
        if n in new:  # a run of changed lines: all its old lines, then all its new ones
            run = n
            while run in new:
                run += 1
            rows = [(b"-", k, lines[k - 1]) for k in range(n, run)]
            rows += [(b"+", k, new[k]) for k in range(n, run)]
        else:
            run, rows = n + 1, [(b" ", n, lines[n - 1])]
        for sign, k, text in rows:
            yield sign + text + b"\n"
            if k == len(lines) and not eof_nl:
                yield _NO_NEWLINE
        n = run


def render_file(
    path: str, source: bytes, edits: Sequence[Edit], old_blob: str, new_blob: str, *, old: str
) -> str:
    """The file's diff: a `diff --git` header with both blob ids and no mode, then
    `git diff -U3` hunks. Every edited file is UTF-8 text."""
    lines, eof_nl = _lines(source)
    new = _edited(lines, edits, old, path)
    a, b = quote_path("a/", path), quote_path("b/", path)
    tab = "\t" if " " in path else ""  # git ends a label with a space in it this way
    out = [f"diff --git {a} {b}\nindex {old_blob}..{new_blob}\n--- {a}{tab}\n+++ {b}{tab}\n"]
    for first, last in _hunks(sorted(new)):
        out.append(b"".join(_hunk(lines, new, first, last, eof_nl)).decode())
    return "".join(out)


def page_tokens(start: int, lists_tokens: int) -> int:
    """The diff tokens a page may carry. Page 1 also carries the unresolved, mention and
    candidate lists (`lists_tokens`), yet keeps room for at least one file's diff."""
    return PAGE_TOKENS if start else max(FIRST_PAGE_MIN_TOKENS, PAGE_TOKENS - lists_tokens)


def page(
    costs: Sequence[int], chars: Sequence[int], start: int, budget: int, char_budget: int
) -> tuple[int, int | None]:
    """(end, next_offset) of the page of files from `start`: files in order while both
    running sums stay within their budgets, and at least one. `next_offset` is None on
    the last page. A prefix cut, so one page's end is the next one's start."""
    if not 0 <= start <= len(costs):
        raise ValueError(f"offset {start} is beyond the plan's {len(costs)} files")
    end, tokens, size = start, 0, 0
    while end < len(costs):
        tokens, size = tokens + costs[end], size + chars[end]
        if end > start and (tokens > budget or size > char_budget):
            break
        end += 1
    return end, end if end < len(costs) else None


def local_check(as_of: str, old: str) -> str:
    """The shell line that lists every whole-word `old` in files that differ from
    `as_of` in the checkout, tracked or untracked, run from any directory."""
    commit = shlex.quote(f"{as_of}^{{commit}}")
    missing = f"loom: {as_of} is not in this clone; git fetch, then run this again"
    return (
        'cd "$(git rev-parse --show-toplevel)" && '
        f"if git cat-file -e {commit} 2>/dev/null; then "
        f"{{ git diff -z --name-only --diff-filter=d {shlex.quote(as_of)}; "
        "git ls-files -z -o --exclude-standard; } "
        # /dev/null makes grep name each file and read no stdin when the list is empty.
        f"| xargs -0 grep -nwF -- {shlex.quote(old)} /dev/null; "
        f"else echo {shlex.quote(missing)} >&2; fi"
    )


def patch_command(org: str, ns: str, target: TargetInfo) -> str:
    """The shell line that applies the whole plan through the CLI. `--symbol-id` pins the
    definition this plan chose, and the CLI sends the checkout's changed paths itself."""
    q = shlex.quote
    return (
        f"loom rename-plan {q(target.old_name)} {q(target.new_name)} --org {q(org)}"
        f" --namespace {q(ns)} --symbol-id {q(target.symbol_id)} --patch | {APPLY_LINE}"
    )
