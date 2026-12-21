"""The coverage words outside the server: the dashboard's generated module and the phrase
fixture its ports test against are current with `server/core/read_envelope.py`, the
fixture holds every word, and a leg reads `<leg words> (<state words>[: <reason words>])`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.codegen import coverage_words
from server.core.read_envelope import LEG_WORDS, REASON_WORDS, STATE_WORDS, leg_phrase

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "coverage_phrases.json"


def test_generated_files_are_current() -> None:
    """Fails when a word changed in read_envelope.py without a rerun of
    scripts/codegen/coverage_words.py, or a generated file was edited by hand."""
    assert coverage_words.main(["--check"]) == 0


def test_fixture_covers_every_word() -> None:
    """Fails when a leg, state or reason with words has no case, or the cases leave out
    a live leg, an unlisted leg, an error-code reason, or a case with no state or reason."""
    cases = json.loads(_FIXTURE.read_text(encoding="utf-8"))["cases"]
    legs = {c["leg"] for c in cases}
    states = {c["state"] for c in cases}
    reasons = {c["reason"] for c in cases}
    assert set(LEG_WORDS) <= legs
    assert set(STATE_WORDS) <= states
    assert set(REASON_WORDS) <= reasons
    live = {leg for leg in legs if leg.startswith("live:")}
    unlisted = legs - set(LEG_WORDS) - live
    error_codes = reasons - set(REASON_WORDS) - {None}
    assert live
    assert unlisted
    assert error_codes
    assert None in states
    assert None in reasons


@pytest.mark.parametrize(
    ("leg", "state", "reason", "phrase"),
    [
        ("knowledge", "cut_off", "deadline", "documents (cut off: ran out of time)"),
        ("tracker", "unavailable", "BACKEND_UNAVAILABLE", "issues and releases (unavailable)"),
        ("knowledge", "partial", "sources_unread", "documents (source states could not be read)"),
        ("profile", None, None, "the profile"),
        (
            "live:team-wiki",
            "skipped",
            "not_permitted",
            "live source team-wiki (skipped: not permitted)",
        ),
        ("archive", "searched", None, "archive"),
    ],
)
def test_leg_phrase(leg: str, state: str | None, reason: str | None, phrase: str) -> None:
    """A state with no words (searched, partial, none) and a reason with no words (an
    error code, none) add nothing, and with neither the parenthesis is left out; a live
    leg reads its name and an unlisted leg reads as its own name."""
    assert leg_phrase(leg, state, reason) == phrase
