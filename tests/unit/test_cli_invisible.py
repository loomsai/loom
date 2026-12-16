"""The SDK's port of the rule for characters that render as nothing (`loom._invisible`,
which `loom docs diff` and `loom docs drafts` print through) against the fixture the
server's rule exports: every code point of every range is written as its escape, and a
draft that adds any reads the banner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from loom import _invisible

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "invisible_chars.json"
RANGES = [(r["first"], r["last"]) for r in json.loads(FIXTURE.read_text())["ranges"]]


@pytest.mark.parametrize(("first", "last"), RANGES)
def test_every_fixture_code_point_renders_escaped(first: int, last: int) -> None:
    for cp in range(first, last + 1):
        assert _invisible.escape(f"a{chr(cp)}b") == f"a⟨U+{cp:04X}⟩b"


def test_text_that_displays_is_kept_and_the_escape_is_stable() -> None:
    text = "Täg — 漢字\U0001f600 x\ty"
    assert _invisible.escape(text) == text
    once = _invisible.escape("x​y\U000e0041")
    assert once == "x⟨U+200B⟩y⟨U+E0041⟩" and _invisible.escape(once) == once


def test_the_banner_counts_what_the_draft_adds() -> None:
    assert _invisible.banner("a​", "a​") == ""
    assert _invisible.banner("a", "a​") == "This draft adds 1 character that does not display"
    assert _invisible.banner("a", "‮a\U000e0041⁠") == (
        "This draft adds 3 characters that do not display"
    )
