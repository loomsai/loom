"""How a document's `decisions:` entry reads as a decision reference
(`knowledge.domain.decision_links`). CH-free."""

from __future__ import annotations

import pytest

from server.knowledge.domain.decision_links import DecisionRef, parse_ref, split_comment

_KEY = "decision:3f9a0c2e7b1d4a55"


def test_parse_ref_drops_a_trailing_comment() -> None:
    """Fails when an item an agent sends with a comment (`<key>  # retry policy`) is not
    read as its key, or a `#` with no space before it is read as a comment (it is part of
    the text, which names no key)."""
    assert parse_ref(f"{_KEY}  # retry policy", "team") == DecisionRef("team", _KEY)
    assert parse_ref(f"{_KEY}#x", "team") is None
    assert split_comment(f" {_KEY}  # retry policy ") == (_KEY, "# retry policy")
    assert split_comment(_KEY) == (_KEY, "")


@pytest.mark.parametrize(
    ("entry", "address"),
    [
        (_KEY, f"team/{_KEY}"),
        (f"code-shop/{_KEY}", f"code-shop/{_KEY}"),
        (f"memory:code-shop/{_KEY}", f"code-shop/{_KEY}"),
    ],
)
def test_every_form_of_a_key_names_one_address(entry: str, address: str) -> None:
    """Fails when the bare, qualified and memory: forms of a key name other addresses: a
    document would then link one decision twice, or a bare key outside its namespace."""
    ref = parse_ref(entry, "team")
    assert ref is not None and ref.address == address
