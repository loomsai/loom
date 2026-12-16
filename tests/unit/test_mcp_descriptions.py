"""The tool texts an agent reads before it serves a meeting or chat decision say to present
an unconfirmed one as a lead and name where the person confirms it: the decision itself
(its Unconfirmed label) or `loom review show <memory_id>`, since a review queue page of
the default window need not hold it."""

from __future__ import annotations

import asyncio

import pytest

from server.transport import mcp_tools
from server.transport.mcp_descriptions import TOOL_DESCRIPTIONS, UNCONFIRMED_LEADS
from server.transport.mcp_op import _INSTEAD

SHOW = "loom review show <memory_id>"
LABEL = "Unconfirmed label"


def _search_text() -> str:
    return next(
        t["description"]
        for t in mcp_tools._synthetic_tool_descriptors_core()
        if t["name"] == "loom_search"
    )


def test_the_sentence_names_the_command_and_the_label() -> None:
    assert SHOW in UNCONFIRMED_LEADS and LABEL in UNCONFIRMED_LEADS
    assert "lead" in UNCONFIRMED_LEADS and "speaker and time" in UNCONFIRMED_LEADS


@pytest.mark.parametrize("op", ["decision.precedents", "context.pack"])
def test_the_decision_reading_ops_carry_it(op: str) -> None:
    assert TOOL_DESCRIPTIONS[op].endswith(UNCONFIRMED_LEADS)


def test_loom_search_carries_it() -> None:
    assert _search_text().endswith(UNCONFIRMED_LEADS)


@pytest.mark.parametrize("toolset", ["core", "coding", "atomic"])
def test_every_listing_with_loom_search_serves_it(toolset: str) -> None:
    tools = asyncio.run(mcp_tools._tools_descriptor(toolset=toolset))
    search = next(t for t in tools if t["name"] == "loom_search")
    assert SHOW in search["description"]


def test_a_review_an_agent_tries_names_where_the_person_reviews_it() -> None:
    text = _INSTEAD["decision.review"]
    assert SHOW in text and LABEL in text
    assert "only a person" in text
