"""`loom.cli_text.actor_text`: how every SDK command line names an actor, so no line
prints a stored `human:` or `process:` prefix."""

from __future__ import annotations

import pytest
from loom.cli_text import actor_text


@pytest.mark.parametrize(
    ("stored", "printed"),
    [
        ("human:ana@acme.com", "ana@acme.com"),
        ("human:<erased>", "<erased>"),
        ("process:ci-bot", "ci-bot (process)"),
        ("person:3f9a0c", "the person (hashed)"),
        ("<erased>", "<erased>"),
        ("", ""),
        ("team:x", "team:x"),
        ("ana", "ana"),
    ],
)
def test_an_actor_prints_without_its_prefix(stored: str, printed: str) -> None:
    assert actor_text(stored) == printed
