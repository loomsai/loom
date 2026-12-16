"""The descriptions an agent reads before it writes a document tell it to send the
revision it read, in the request field the op takes."""

from __future__ import annotations

import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.mcp_descriptions import TOOL_DESCRIPTIONS


@pytest.mark.parametrize("op", ["knowledge.add", "knowledge.upsert", "knowledge.delete"])
def test_write_descriptions_ask_for_the_revision(op: str) -> None:
    """Fails when a document write's description does not name `expected_revision`, or
    names it for an op that does not take it: an agent then writes over a revision it
    never read, and an edit someone made since is lost without a conflict."""
    assert "expected_revision" in OPERATIONS_BY_NAME[op].input_model.model_fields
    assert "`expected_revision" in TOOL_DESCRIPTIONS[op]


def test_the_upsert_description_says_what_a_conflict_stored() -> None:
    """Fails when the upsert description stops telling an agent that a conflict stored
    nothing and that it reads `outcome`: it would then report its edit as saved."""
    text = TOOL_DESCRIPTIONS["knowledge.upsert"]
    assert "`outcome: conflict`" in text and "stores nothing" in text
    assert "Read `outcome` in every answer." in text


def test_the_upsert_description_names_derived_from() -> None:
    """Fails when the upsert description stops naming `derived_from`, or names a field the
    op does not take: an agent then stores a page built from other documents that no
    change of a source ever marks."""
    assert "derived_from" in OPERATIONS_BY_NAME["knowledge.upsert"].input_model.model_fields
    text = TOOL_DESCRIPTIONS["knowledge.upsert"]
    assert "`derived_from`" in text and "`cited_chunks`" in text
