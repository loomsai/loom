"""The one rule for characters that render as nothing (`server/core/invisible_chars.py`):
what it escapes, that an escape escapes nothing again, that a JSON literal carries them
as `\\uXXXX` escapes, and that the fixture its ports read holds every range it takes."""

from __future__ import annotations

import json
from pathlib import Path

from server.core.invisible_chars import escape_invisible, json_literal

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "invisible_chars.json"


def test_each_character_that_renders_as_nothing_is_written_visibly() -> None:
    """Fails when a tag character, a bidi control, a zero-width character, a variation
    selector or a Hangul filler reaches a reader as itself."""
    text = "a\U000e0041b‮c​d️e\U000e0100fㅤg͏h"
    assert escape_invisible(text) == (
        "a⟨U+E0041⟩b⟨U+202E⟩c⟨U+200B⟩d⟨U+FE0F⟩e⟨U+E0100⟩f⟨U+3164⟩g⟨U+034F⟩h"
    )


def test_an_escape_is_escaped_once() -> None:
    """Fails when escaping an escaped line changes it (a line is escaped once, yet a
    field already escaped may be built into it)."""
    once = escape_invisible("Token‮validation \U000e0041")
    assert escape_invisible(once) == once and "‮" not in once


def test_a_json_literal_escapes_what_renders_as_nothing() -> None:
    """Fails when a value quoted into a ready-to-run call carries a character the line
    escape rewrites (the call would then name another value), a line or paragraph
    separator raw, or other non-ASCII text as escapes."""
    value = ["Größe 日本", "a\U000e0041b\u202ec\u200bd\u2028e\u2029f"]
    literal = json_literal(value)
    assert literal == ('["Größe 日本", "a\\udb40\\udc41b\\u202ec\\u200bd\\u2028e\\u2029f"]')
    assert json.loads(escape_invisible(literal)) == value


def test_the_fixture_holds_every_range_the_rule_takes() -> None:
    """Fails when a code point the rule escapes is outside the fixture's ranges, or one
    inside is not escaped: the ports outside the server test against the fixture."""
    ranges = json.loads(_FIXTURE.read_text(encoding="utf-8"))["ranges"]
    inside = {cp for r in ranges for cp in range(r["first"], r["last"] + 1)}
    escaped = {
        cp
        for cp in range(0x110000)
        if not 0xD800 <= cp <= 0xDFFF and escape_invisible(chr(cp)) != chr(cp)
    }
    assert escaped == inside
