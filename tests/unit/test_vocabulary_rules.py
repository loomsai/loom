"""The pure rules of a vocabulary entry: which entries agents may be told, and which
value a register keeps for a field it does not send."""

from __future__ import annotations

import pytest

from server.identity.domain.vocabulary import deliverable, kept


@pytest.mark.parametrize(
    ("status", "notes", "refs", "expected"),
    [
        ("accepted", "Excludes test accounts.", [], True),
        ("accepted", "", ["0123456789:models/customer.py"], True),
        ("accepted", "", [], False),
        ("pending", "Excludes test accounts.", ["0123456789:models/customer.py"], False),
        ("tombstoned", "Excludes test accounts.", [], False),
    ],
)
def test_an_accepted_entry_with_notes_or_refs_is_deliverable(
    status: str, notes: str, refs: list[str], expected: bool
) -> None:
    assert deliverable(status, notes, refs) is expected


def test_a_field_not_sent_keeps_the_stored_value_and_a_new_entry_the_default() -> None:
    assert kept("new", "stored", "") == "new"
    assert kept("", "stored", "x") == ""
    assert kept(None, "stored", "") == "stored"
    assert kept(None, None, "default") == "default"
