"""A run's free text as the server stores it: control characters dropped and credentials
masked before the cut, then a blacklist match empties it."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app import blacklist_guard
from server.memory.domain.sensitivity import high_spans, mask_high
from server.tasks.app import run_text
from server.tasks.domain.run_text import clean

TOKEN = "ghp_" + "a" * 36


def test_control_characters_are_dropped() -> None:
    assert clean("ran\x00 py\x1btest\x7f\n\tok", 300) == "ran pytest\n\tok"


def test_a_token_straddling_the_limit_is_masked_never_half_kept() -> None:
    text = "token " + TOKEN
    assert clean(text, 16) == "token [redacted]"
    assert clean(text, 12) == "token [redac"
    assert "ghp_" not in clean(text, 10)


def test_mask_high_merges_overlapping_spans() -> None:
    text = f"key {TOKEN} end"
    assert high_spans(text)
    assert mask_high(text) == "key [redacted] end"
    # Two shapes over one value (as written and with JSON escapes undone) are one mask.
    escaped = 'v "' + TOKEN.replace("_", "\\u005f") + '" w'
    assert mask_high(escaped).count("[redacted]") == 1
    assert mask_high("nothing to hide") == "nothing to hide"


def test_mask_high_keeps_the_text_between_two_credentials() -> None:
    assert mask_high(f"{TOKEN} and {TOKEN}") == "[redacted] and [redacted]"


CHECKED: list[str] = []
HITS: list[str] = []


@pytest.fixture(autouse=True)
def _blacklist(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace's one pattern is the substring `secret-project`."""
    CHECKED.clear()
    HITS.clear()

    async def find_match(*, org: str, namespace: str, value: str) -> Any:
        CHECKED.append(value)
        if "secret-project" not in value:
            return None
        return blacklist_guard.BlacklistPattern(
            pattern_id="p1",
            org=org,
            namespace=namespace,
            pattern="secret-project",
            pattern_type="substring",
            scope="namespace",
            reason="",
        )

    async def note_hit(pattern_id: str) -> None:
        HITS.append(pattern_id)

    monkeypatch.setattr(blacklist_guard, "find_match", find_match)
    monkeypatch.setattr(blacklist_guard, "note_hit", note_hit)


@pytest.mark.asyncio
async def test_a_blacklisted_text_is_emptied_named_and_counted() -> None:
    values, skipped = await run_text.masked(
        "o",
        "n",
        {
            "doing": ("editing secret-project", 300),
            "last_action": ("ran pytest", 200),
            "summary": ("ran pytest", 200),
            "note": ("", 200),
        },
    )
    assert values == {"doing": "", "last_action": "ran pytest", "summary": "ran pytest", "note": ""}
    assert skipped == ["doing: blacklisted"]
    assert CHECKED == ["editing secret-project", "ran pytest"], "one check per distinct text"
    assert HITS == ["p1"]


@pytest.mark.asyncio
async def test_texts_are_masked_in_order_with_one_check_per_distinct_text() -> None:
    texts = [("ran pytest", 200), ("token " + TOKEN, 300), ("in secret-project", 200)]
    stored = await run_text.masked_texts("o", "n", [*texts, ("ran pytest", 200), ("", 200)])
    assert stored == ["ran pytest", "token [redacted]", "", "ran pytest", ""]
    assert CHECKED == ["ran pytest", "token [redacted]", "in secret-project"]
    assert HITS == ["p1"]
