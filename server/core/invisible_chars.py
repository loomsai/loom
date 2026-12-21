"""Characters that render as nothing, and the visible escape Loom writes in their place.

One rule for every reader who cannot see such a character: a skill package's check
refuses or reports it (`server/identity/domain/skill_format.py`), and the file hook writes
it as `⟨U+XXXX⟩` before a coding agent reads a document's text, or as a JSON `\\uXXXX`
escape inside a ready-to-run call or an MCP tool result's text block (`json_literal`), or
as a backslash escape inside a quoted name (`backslash_escape_invisible`). The ranges are
written as code points, never as literal characters, and exported to
`tests/fixtures/invisible_chars.json` (`scripts/codegen/invisible_chars.py`) so the
dashboard's and the SDK's ports test against the same table. Pure."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import Any

Ranges = tuple[tuple[int, int], ...]

_IDEOGRAPHS: Ranges = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0x20000, 0x3FFFD))
# The supplementary variation selectors: after a CJK ideograph one selects a glyph
# variant; anywhere else it carries bytes no reader sees.
_SUPPLEMENTARY_SELECTORS: Ranges = ((0xE0100, 0xE01EF),)
# The tag block. Inside one of the flag sequences below, a tag spells the flag; anywhere
# else it carries text no reader sees.
_TAGS: Ranges = ((0xE0000, 0xE007F),)
# The three emoji tag sequences, the flags of England, Scotland and Wales: a black flag,
# the subdivision code in tag letters (U+E0000 plus each ASCII letter), a cancel tag.
_TAG_FLAGS = tuple(
    (0x1F3F4, *(0xE0000 + ord(c) for c in code), 0xE007F) for code in ("gbeng", "gbsct", "gbwls")
)
# The explicit bidirectional controls.
_BIDI_CONTROLS: Ranges = ((0x202A, 0x202E), (0x2066, 0x2069))
_HIDING: Ranges = _TAGS + _BIDI_CONTROLS
# Every other character of category Cf (the three implicit directional marks among them),
# and the Mongolian and the basic variation selectors.
_FORMATTING: Ranges = (
    (0x00AD, 0x00AD),
    (0x0600, 0x0605),
    (0x061C, 0x061C),
    (0x06DD, 0x06DD),
    (0x070F, 0x070F),
    (0x0890, 0x0891),
    (0x08E2, 0x08E2),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x2060, 0x2064),
    (0x206A, 0x206F),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFF9, 0xFFFB),
    (0x110BD, 0x110BD),
    (0x110CD, 0x110CD),
    (0x13430, 0x1343F),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
)
# Not Cf, yet drawn as nothing: the combining grapheme joiner and the Hangul fillers.
_FILLING: Ranges = ((0x034F, 0x034F), (0x115F, 0x1160), (0x3164, 0x3164), (0xFFA0, 0xFFA0))
_RENDERS_AS_NOTHING: Ranges = _HIDING + _FORMATTING + _SUPPLEMENTARY_SELECTORS + _FILLING
# DEL and the C1 controls, which JSON writes raw where it escapes the C0 ones: drawn as
# nothing, and a reader may break a line at U+0085 (NEL).
_DEL_AND_C1: Ranges = ((0x007F, 0x009F),)
# The line and paragraph separators, which a reader may break a line at.
_SEPARATORS: Ranges = ((0x2028, 0x2029),)


def _set(ranges: Ranges) -> str:
    """A regex character set of `ranges`, each code point written as an escape."""
    return "[" + "".join(rf"\U{a:08x}-\U{b:08x}" for a, b in ranges) + "]"


def _run(code_points: Sequence[int]) -> str:
    """A regex of `code_points` in a row, each written as an escape."""
    return "".join(rf"\U{cp:08x}" for cp in code_points)


def _inside(sequences: Sequence[Sequence[int]]) -> str:
    """A regex that takes a code point of one of `sequences`, past its first, only where
    the rest of that sequence surrounds it: one branch per position, with the code points
    before it as a lookbehind (`re` takes only a fixed-width one) and those after it as a
    lookahead."""
    return "|".join(
        f"(?<={_run(seq[:i])}){_run(seq[i : i + 1])}(?={_run(seq[i + 1 :])})"
        for seq in sequences
        for i in range(1, len(seq))
    )


# A tag inside one of the flag sequences. The lookahead first keeps the branches off
# every character that is not a tag.
_FLAG_TAG = f"(?={_set(_TAGS)})(?:{_inside(_TAG_FLAGS)})"
# Characters that hide or reorder text: a tag outside the flag sequences, the explicit
# bidirectional controls, and a supplementary variation selector that follows no CJK
# ideograph.
HIDDEN = re.compile(
    f"(?!{_FLAG_TAG}){_set(_TAGS)}|{_set(_BIDI_CONTROLS)}"
    f"|(?<!{_set(_IDEOGRAPHS)}){_set(_SUPPLEMENTARY_SELECTORS)}"
)
# Every other character of category Cf, the variation selectors HIDDEN does not take
# (the Mongolian and the basic ones, and a supplementary one after an ideograph), and the
# tags of the flag sequences.
# tests/unit/test_skill_format_rules.py holds HIDDEN and FORMAT to `unicodedata`.
FORMAT = re.compile(
    f"{_set(_FORMATTING)}|(?<={_set(_IDEOGRAPHS)}){_set(_SUPPLEMENTARY_SELECTORS)}|{_FLAG_TAG}"
)
# Whatever HIDDEN or FORMAT takes, and the fillers: a supplementary selector either way.
INVISIBLE = re.compile(_set(_RENDERS_AS_NOTHING))
# A run of tags outside the flag sequences: text no reader sees, which a document write
# removes, while the tags that spell a flag stay.
TAGS_OUTSIDE_FLAGS = re.compile(f"(?:(?!{_FLAG_TAG}){_set(_TAGS)})+")
# One explicit bidirectional control: kept in stored text, shown escaped and counted.
BIDI = re.compile(_set(_BIDI_CONTROLS))
_JSON_ESCAPED = re.compile(_set(_RENDERS_AS_NOTHING + _DEL_AND_C1 + _SEPARATORS))


def escape_invisible(text: str) -> str:
    """`text` with each character that renders as nothing written as `⟨U+XXXX⟩` (U+27E8,
    U+27E9), the rest kept. Idempotent: the escape holds none of these characters."""
    return INVISIBLE.sub(lambda m: f"⟨U+{ord(m.group()):04X}⟩", text)


def strip_invisible(text: str) -> str:
    """`text` without the characters that render as nothing, wherever they stand."""
    return INVISIBLE.sub("", text)


def backslash_escape_invisible(text: str) -> str:
    """`text` with each character that renders as nothing written as `repr` writes one
    that does not print: `\\xXX`, `\\uXXXX`, or `\\UXXXXXXXX` past the basic plane. For a
    quoted name (`server.core.listed_names`), where the escape is no longer than the
    character's escaped JSON form."""
    return INVISIBLE.sub(lambda m: m.group().encode("unicode_escape").decode("ascii"), text)


def json_literal(
    value: object,
    *,
    default: Callable[[Any], Any] | None = None,
    separators: tuple[str, str] | None = None,
) -> str:
    """`value` as JSON with non-ASCII text as itself, which costs fewer tokens than
    `\\uXXXX` runs, except what renders as nothing, DEL and the C1 controls (NEL among
    them) and the line and paragraph separators: those are `\\uXXXX` escapes, so a
    ready-to-run call stays one valid line that `escape_invisible` leaves alone, and a
    model reading a tool result sees each one. In dumped JSON such characters occur only
    inside strings, so each is replaced in place. `default` and `separators` are
    `json.dumps`'s: what `default` returns for a value JSON has no type for is written,
    and escaped, the same way."""
    text = json.dumps(value, ensure_ascii=False, default=default, separators=separators)
    return _JSON_ESCAPED.sub(lambda m: json.dumps(m.group())[1:-1], text)


def export_ranges() -> list[tuple[int, int, str]]:
    """(first, last, class) of every range the rule takes, by first code point. A
    supplementary variation selector is class `vs_after_no_ideograph`: hidden unless an
    ideograph comes before it. The tag block, flag-sequence tags included, is class
    `hidden`: the ports escape every class alike."""
    classes: Sequence[tuple[str, Ranges]] = (
        ("hidden", _HIDING),
        ("format", _FORMATTING),
        ("vs_after_no_ideograph", _SUPPLEMENTARY_SELECTORS),
        ("filler", _FILLING),
    )
    return sorted((a, b, name) for name, ranges in classes for a, b in ranges)


__all__ = [
    "BIDI",
    "FORMAT",
    "HIDDEN",
    "INVISIBLE",
    "TAGS_OUTSIDE_FLAGS",
    "backslash_escape_invisible",
    "escape_invisible",
    "export_ranges",
    "json_literal",
    "strip_invisible",
]
