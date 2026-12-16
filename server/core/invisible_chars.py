"""Characters that render as nothing, and the visible escape Loom writes in their place.

One rule for every reader who cannot see such a character: a skill package's check
refuses or reports it (`server/identity/domain/skill_format.py`), and the file hook writes
it as `⟨U+XXXX⟩` before a coding agent reads a document's text, or as a JSON `\\uXXXX`
escape inside a ready-to-run call (`json_literal`). The ranges are written as code
points, never as literal characters, and exported to `tests/fixtures/invisible_chars.json`
(`scripts/codegen/invisible_chars.py`) so the dashboard's and the SDK's ports test against
the same table. Pure."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

Ranges = tuple[tuple[int, int], ...]

_IDEOGRAPHS: Ranges = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0x20000, 0x3FFFD))
# The supplementary variation selectors: after a CJK ideograph one selects a glyph
# variant; anywhere else it carries bytes no reader sees.
_SUPPLEMENTARY_SELECTORS: Ranges = ((0xE0100, 0xE01EF),)
# The tag block and the explicit bidirectional controls.
_HIDING: Ranges = ((0x202A, 0x202E), (0x2066, 0x2069), (0xE0000, 0xE007F))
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
# The line and paragraph separators, which a reader may break a line at.
_SEPARATORS: Ranges = ((0x2028, 0x2029),)


def _set(ranges: Ranges) -> str:
    """A regex character set of `ranges`, each code point written as an escape."""
    return "[" + "".join(rf"\U{a:08x}-\U{b:08x}" for a, b in ranges) + "]"


# Characters that hide or reorder text: the tag block, the explicit bidirectional
# controls, and a supplementary variation selector that follows no CJK ideograph.
HIDDEN = re.compile(f"{_set(_HIDING)}|(?<!{_set(_IDEOGRAPHS)}){_set(_SUPPLEMENTARY_SELECTORS)}")
# Every other character of category Cf, the variation selectors HIDDEN does not take
# (the Mongolian and the basic ones, and a supplementary one after an ideograph).
# tests/unit/test_skill_format_rules.py holds HIDDEN and FORMAT to `unicodedata`.
FORMAT = re.compile(f"{_set(_FORMATTING)}|(?<={_set(_IDEOGRAPHS)}){_set(_SUPPLEMENTARY_SELECTORS)}")
# Whatever HIDDEN or FORMAT takes, and the fillers: a supplementary selector either way.
_INVISIBLE = re.compile(_set(_RENDERS_AS_NOTHING))
_JSON_ESCAPED = re.compile(_set(_RENDERS_AS_NOTHING + _SEPARATORS))


def escape_invisible(text: str) -> str:
    """`text` with each character that renders as nothing written as `⟨U+XXXX⟩` (U+27E8,
    U+27E9), the rest kept. Idempotent: the escape holds none of these characters."""
    return _INVISIBLE.sub(lambda m: f"⟨U+{ord(m.group()):04X}⟩", text)


def json_literal(value: object) -> str:
    """`value` as JSON with non-ASCII text as itself, which costs fewer tokens than
    `\\uXXXX` runs, except what renders as nothing and the line and paragraph separators:
    those are `\\uXXXX` escapes, so a ready-to-run call stays one valid line that
    `escape_invisible` leaves alone. In dumped JSON such characters occur only inside
    strings, so each is replaced in place."""
    text = json.dumps(value, ensure_ascii=False)
    return _JSON_ESCAPED.sub(lambda m: json.dumps(m.group())[1:-1], text)


def export_ranges() -> list[tuple[int, int, str]]:
    """(first, last, class) of every range the rule takes, by first code point. A
    supplementary variation selector is class `vs_after_no_ideograph`: hidden unless an
    ideograph comes before it."""
    classes: Sequence[tuple[str, Ranges]] = (
        ("hidden", _HIDING),
        ("format", _FORMATTING),
        ("vs_after_no_ideograph", _SUPPLEMENTARY_SELECTORS),
        ("filler", _FILLING),
    )
    return sorted((a, b, name) for name, ranges in classes for a, b in ranges)


__all__ = ["FORMAT", "HIDDEN", "escape_invisible", "export_ranges", "json_literal"]
