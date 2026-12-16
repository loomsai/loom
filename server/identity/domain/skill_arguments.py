"""The arguments an example call of a skill passes that its operation does not take.

A skill's text teaches a session calls by example. An example that passes an argument
the operation has no field for teaches a call whose argument the server ignores, so
the step it describes does nothing. `argument_findings` reports each such argument as
the finding `unknown_argument`. It refuses nothing.

An example call is a code span, or a fenced block read whole, whose trimmed text is an
optional head and then, on the head's line, one mapping that opens at the first `{` and
closes at the text's last character. Four forms, and nothing else is a call:

- `loom_op {op: <name>, arguments: {...}}`: the keys of `arguments` are checked against
  the operation `op` names;
- the same mapping with no head;
- `<tool> {...}`, the head a Loom MCP tool that serves one operation;
- `<operation> {...}`, the head a dotted operation name.

No operation is inferred from the prose around a span. A mapping is read by its
punctuation alone (`_entries`): nothing is loaded as YAML or JSON, so JSON and the
short form read alike and a hostile text costs one pass. An entry with no `:` at the
top level (an ellipsis, a `<placeholder>`, a bare name) stands for fields the text
leaves out and is skipped.

Pure: no I/O. The caller passes `taken`, the names each operation and tool of the
serving build takes, so a repository test and the server read one text the same way.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence

from server.identity.domain.skill_format import (
    FILE_BYTES_MAX,
    SKILL_FILE,
    Note,
    _Notes,
    _utf8,
    _within_package_limits,
    code_blocks,
    code_spans,
)

# not a setting: a report's size, the same on every build that answers the finding
ARGUMENT_FINDINGS_MAX = 20

CODE = "unknown_argument"
# The MCP tool that takes an operation's name and its arguments in one mapping.
_ENVELOPE_TOOL = "loom_op"
# not a setting: the longest operation or tool name a message quotes
_NAME_CHARS_MAX = 64

_HEAD = re.compile(r"[A-Za-z0-9_.]*")
# A key is compared only when it is shaped as a field name, which is also what makes it
# safe to quote in a message.
_FIELD = re.compile(r"[a-z][a-z0-9_]{0,63}")
_OPERATION = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
# What structures a mapping: a whole quoted string (a backslash skips the next character
# inside one), a quote that never closes, a bracket, a comma, a colon.
_TOKEN = re.compile(r""""(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|["'{}\[\]():,]""", re.DOTALL)
_OPENERS = "{[("
_CLOSERS = "}])"

# One top-level entry of a mapping: where it starts, where its first top-level colon is
# (-1 for none) and where it ends, as offsets into the text.
_Entry = tuple[int, int, int]


def _entries(text: str, start: int, end: int) -> list[_Entry] | None:
    """The top-level entries of the mapping `text[start:end]`, which opens at `start`,
    or None when it is not one mapping that closes at `end - 1`: a quote or a bracket
    that does not balance, or text after the closing brace.

    One pass over the structural characters, with a depth counter and no stack. It
    stops at the first quote that never closes and at the first return to depth zero, so
    its cost is linear in the text whatever the text holds.
    """
    out: list[_Entry] = []
    depth, entry, colon = 0, start + 1, -1
    for token in _TOKEN.finditer(text, start, end):
        at, char = token.start(), token.group()
        if len(char) > 1:
            continue  # a quoted string: nothing inside it is structure
        if char in "\"'":
            return None
        if char in _OPENERS:
            depth += 1
        elif char in _CLOSERS:
            depth -= 1
            if depth == 0:
                out.append((entry, colon, at))
                return out if at == end - 1 else None
        elif depth == 1 and char == ",":
            out.append((entry, colon, at))
            entry, colon = at + 1, -1
        elif depth == 1 and char == ":" and colon < 0:
            colon = at
    return None


def _unquoted(text: str) -> str:
    """`text` trimmed, with one pair of surrounding quotes dropped."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _keys(text: str, entries: Sequence[_Entry]) -> Iterator[tuple[str, int, int, int]]:
    """Each entry that has a key: the key, the offset of the entry's first character
    that is not white space, and the bounds of its value."""
    for start, colon, end in entries:
        if colon < 0:
            continue
        raw = text[start:colon]
        yield _unquoted(raw), start + len(raw) - len(raw.lstrip()), colon + 1, end


def _call(text: str, taken: Mapping[str, frozenset[str] | None]) -> Iterator[tuple[str, str, int]]:
    """The arguments of the example call `text` that its operation does not take, each
    as the operation's name as written, the argument and the offset of its key in
    `text`. Nothing when `text` is none of the four forms, or names an operation or a
    tool that `taken` lacks or maps to None."""
    if not text.endswith("}"):
        return
    opened = text.find("{")
    # The head stands on the mapping's own line: a name on the line above is prose.
    head = text[: max(opened, 0)].rstrip(" \t")
    if opened < 0 or not _HEAD.fullmatch(head):
        return
    entries = _entries(text, opened, len(text))
    if entries is None:
        return
    name = head
    if head in ("", _ENVELOPE_TOOL):
        values = {key: (a, b) for key, _, a, b in reversed(list(_keys(text, entries)))}
        if "op" not in values or "arguments" not in values:
            return
        name = _unquoted(text[slice(*values["op"])])
        a, b = values["arguments"]
        inner = text[a:b].strip()
        if not inner.startswith("{") or not _OPERATION.fullmatch(name):
            return
        a = text.index("{", a)
        entries = _entries(text, a, a + len(inner))
        if entries is None:
            return
    names = taken.get(name)
    if names is None or len(name) > _NAME_CHARS_MAX:
        return
    for key, at, _, _ in _keys(text, entries):
        if _FIELD.fullmatch(key) and key not in names:
            yield name, key, at


def _hits(text: str, taken: Mapping[str, frozenset[str] | None]) -> list[tuple[int, str, str]]:
    """The `(line, operation, argument)` of one file's text, each once, in line order: a
    one-line fence is read as a line and as a block and answers once."""
    found: dict[tuple[int, str, str], None] = {}
    for spans in (code_spans(text), code_blocks(text)):
        for first, span in spans:
            call = span.strip()
            lead = len(span) - len(span.lstrip())
            line, counted = first, 0
            for name, key, at in _call(call, taken):
                # Keys come in the order of the text, so the lines are counted once.
                line += span.count("\n", counted, lead + at)
                counted = lead + at
                found.setdefault((line, name, key))
    return sorted(found, key=lambda hit: hit[0])


def argument_findings(
    files: Sequence[tuple[str, str]], taken: Mapping[str, frozenset[str] | None]
) -> list[Note]:
    """The findings `unknown_argument` of a package: each top-level argument of an
    example call that the called operation does not take, at the line of its key.

    `taken` maps an operation's name, and the name of an MCP tool that serves one, to
    the names a call of it may carry, or to None for an operation that keeps fields it
    has no name for. A name that is not a key reports nothing. The Markdown files are
    read `SKILL.md` first and the rest by the path's UTF-8 bytes, and the first
    `ARGUMENT_FINDINGS_MAX` findings in that order, then by line, are answered. Nothing
    is read of a package over a package size limit, nor of a file over `FILE_BYTES_MAX`.
    """
    sizes = [len(_utf8(text)) for _, text in files]
    if not _within_package_limits(len(files), sizes):
        return []
    notes = _Notes()
    markdown = [
        (path, text)
        for (path, text), size in zip(files, sizes, strict=True)
        if path.lower().endswith(".md") and size <= FILE_BYTES_MAX
    ]
    for path, text in sorted(markdown, key=lambda f: (f[0] != SKILL_FILE, _utf8(f[0]))):
        for line, name, key in _hits(text, taken):
            notes.find(
                CODE,
                path,
                line,
                f"`{name}` takes no argument `{key}`",
                subject=f"{line}:{name}:{key}",
            )
            if len(notes.findings) == ARGUMENT_FINDINGS_MAX:
                return notes.findings
    return notes.findings
