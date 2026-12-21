"""Token estimates for text Loom hands an agent, where no provider count exists: UTF-8
bytes / 4 times a factor for the content class. Characters undercount non-ASCII text,
and tokenizers split JSON, shell output, chat logs and tables finer than prose.

Pure: no settings and no I/O.
"""

from __future__ import annotations

import math
import re
import string
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any, Final, Literal, cast

TokenClass = Literal[
    "prose", "code", "transcript", "issue", "tool_definition", "json", "shell", "chat", "table"
]
# Code, transcripts and issues tokenize as prose does, so they need no detection.
TOKEN_CLASS_FACTORS: Final[Mapping[TokenClass, float]] = MappingProxyType(
    {
        "prose": 1.0,
        "code": 1.0,
        "transcript": 1.0,
        "issue": 1.0,
        "tool_definition": 1.0,
        "json": 1.15,
        "shell": 1.15,
        "chat": 1.25,
        "table": 1.6,
    }
)
BASIS: Final = "estimated_bytes_by_class"
SHORT_LEAF_BYTES: Final = 64  # a shorter string is an identifier or a value: json
SAMPLE_CHARS: Final = 65_536  # classification reads at most this much of a leaf
LINE_RULE_MIN_LINES: Final = 3  # fewer non-empty lines than this is prose
UINT32_MAX: Final = 0xFFFFFFFF  # not a setting: the ledger column is a UInt32

_TIME = (
    r"\[?(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\d{1,2}:\d{2}(?::\d{2})?)\]?"
)
# An optional time, then a speaker: a word that starts with a letter, a colon and a space
# or the line's end. A line number (`12:`) or a URL scheme (`https:`) names no speaker.
_CHAT_LINE = re.compile(rf"(?:{_TIME}\s*)?([^\W\d_]\w{{0,31}}):(?:\s|$)")
# A prompt or quote marker, or the permission column of a long listing.
_SHELL_LINE = re.compile(r"[$#>] |[dl-][rwx-]{9}\s")
_TRACEBACK = "Traceback (most recent call last):"
# The walk's mark that it leaves the innermost container on its path.
_LEAVE = object()


def _utf8_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8", "replace"))


def _share(lines: list[str], hit: Callable[[str], object]) -> float:
    return sum(1 for line in lines if hit(line)) / len(lines)


def _bracketed(text: str) -> bool:
    head = text[:SAMPLE_CHARS].lstrip()[:1]
    tail = text[-SAMPLE_CHARS:].rstrip()[-1:]
    return head in ("{", "[") and tail in ("}", "]")


def _chat(lines: list[str]) -> bool:
    """At least half the lines open with a speaker, and the speakers repeat: a
    `Key: value` block names each key once."""
    speakers = [match[1] for line in lines if (match := _CHAT_LINE.match(line))]
    return 2 * len(speakers) >= len(lines) and 2 * len(set(speakers)) <= len(speakers)


def classify_leaf(text: str, *, item_kind: str = "") -> TokenClass:
    """The content class of one string: json for a short string or a bracketed one (read
    from its first and last `SAMPLE_CHARS` characters), else the class `item_kind` names,
    else a table, chat log or shell output by the shapes of the lines in its first
    `SAMPLE_CHARS` characters, else prose. A line rule reads a line as written: an
    indented `#` comment is no shell prompt."""
    # A string of 64 characters or more holds at least 64 bytes.
    if (len(text) < SHORT_LEAF_BYTES and _utf8_len(text) < SHORT_LEAF_BYTES) or _bracketed(text):
        return "json"
    if item_kind in TOKEN_CLASS_FACTORS:
        return cast(TokenClass, item_kind)
    sample = text[:SAMPLE_CHARS]
    lines = [line for line in sample.splitlines() if line.strip()]
    if len(lines) < LINE_RULE_MIN_LINES:
        return "prose"
    tabular = _share(lines, lambda line: "|" in line or "\t" in line or line.count(",") >= 2)
    if tabular >= 0.5:
        non_space = sum(map(len, sample.split()))
        if sum(map(sample.count, string.digits)) >= 0.3 * non_space:
            return "table"
    if _chat(lines):
        return "chat"
    if _share(lines, _SHELL_LINE.match) >= 0.3 or _TRACEBACK in sample:
        return "shell"
    return "prose"


def estimate_text(text: str, cls: TokenClass) -> int:
    """Estimated tokens of `text` read as class `cls`: ceil(UTF-8 bytes / 4 * factor)."""
    return min(UINT32_MAX, math.ceil(_utf8_len(text) / 4 * TOKEN_CLASS_FACTORS[cls]))


def estimate_value(value: Any, *, item_kind: str = "") -> int:
    """Estimated tokens of `value` as compact JSON: its structure (braces, keys,
    separators, numbers and each string's quotes) as json, and each string by its own
    class (`classify_leaf`). A pydantic model is dumped first, and any other value JSON
    cannot hold is read as its text. `None` is 0, and so is a value that fails to read.
    The walk keeps its own stack, so no depth raises. A container shared by two places
    counts at each, as JSON writes it twice; one that holds itself ends the cycle there."""
    if value is None:
        return 0
    try:
        if hasattr(value, "model_dump"):
            value = value.model_dump(mode="json")
        by_class = dict.fromkeys(TOKEN_CLASS_FACTORS, 0)
        structure = 0
        # The ids of the containers above the node, innermost last, so popitem() leaves it.
        path: dict[int, None] = {}
        stack = [value]
        while stack:
            node = stack.pop()
            if node is _LEAVE:
                path.popitem()
            elif isinstance(node, str):
                structure += 2
                by_class[classify_leaf(node, item_kind=item_kind)] += _utf8_len(node)
            elif isinstance(node, dict | list | tuple):
                if id(node) in path:
                    continue
                path[id(node)] = None
                stack.append(_LEAVE)
                # Its brackets and the commas between its items.
                structure += 2 + max(len(node) - 1, 0)
                if isinstance(node, dict):
                    # Each key's quotes and colon.
                    structure += sum(_utf8_len(str(key)) + 3 for key in node)
                    stack.extend(node.values())
                else:
                    stack.extend(node)
            elif node is None:
                structure += 4
            elif isinstance(node, int | float):  # bool included: True and true are 4 long
                structure += len(repr(node))
            else:
                stack.append(str(node))
        by_class["json"] += structure
        tokens = sum(n * TOKEN_CLASS_FACTORS[cls] for cls, n in by_class.items()) / 4
        return min(UINT32_MAX, math.ceil(tokens))
    except Exception:  # noqa: BLE001 — the size is telemetry, never a failure
        return 0
