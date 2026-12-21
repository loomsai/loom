"""Every registered card column through every card write: a stored row holds a value other
than its default in each, a description edit keeps each of the others, a moved card takes
each to its new namespace and leaves each at its default, and a removed source's card is
written back with each at its default. A column added to CARD_DEFAULTS joins the cases
here with a value in STORED."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from server.knowledge.app import catalog_admin
from server.knowledge.store.catalog import CARD_DEFAULTS
from tests.unit.card_world import NS, ORG, CardWorld, update
from tests.unit.card_world import world as world  # the fixture

# The card table's own statements run, not the unit default's drop.
pytestmark = pytest.mark.source_controls

# A value other than its default for every registered column.
STORED: dict[str, Any] = {
    "description": "Holds the chat of the support team",
    "tags": ["team:support"],
    "item_descriptions": {"channel:C1": "Handoffs"},
    "item_tags": {"channel:C1": ["team:oncall"]},
    "authority": "primary",
    "examples": '[{"query":"open incidents"}]',
    "archived_on": date(2026, 1, 31),
    "preferred_sources": ["new-wiki", "handbooks/handbook"],
}


def test_every_column_has_a_stored_value_other_than_its_default() -> None:
    assert set(STORED) == set(CARD_DEFAULTS)
    assert all(STORED[c] != CARD_DEFAULTS[c] for c in CARD_DEFAULTS)


@pytest.mark.parametrize("column", sorted(set(CARD_DEFAULTS) - {"description"}))
async def test_a_description_edit_keeps_every_other_column(world: CardWorld, column: str) -> None:
    world.store(NS, "team-chat", "s_1", **STORED)
    await catalog_admin.update_card(
        world.sources["team-chat"], update(description="Holds the support team's handoffs")
    )
    (row,) = world.written()
    assert row["description"] == "Holds the support team's handoffs"
    assert row[column] == STORED[column]


@pytest.mark.parametrize("column", sorted(CARD_DEFAULTS))
async def test_a_moved_card_takes_every_column_and_leaves_its_defaults(
    world: CardWorld, column: str
) -> None:
    world.store(NS, "repo:r1", "", **STORED)
    await catalog_admin.move_card(ORG, "repo:r1", NS, "archive")
    moved, left = world.written()
    assert (moved["namespace"], moved["card_key"], moved["source_id"]) == ("archive", "repo:r1", "")
    assert moved[column] == STORED[column]
    assert (left["namespace"], left["card_key"]) == (NS, "repo:r1")
    assert left[column] == CARD_DEFAULTS[column]


@pytest.mark.parametrize("column", sorted(CARD_DEFAULTS))
async def test_a_removed_sources_card_is_written_back_blank(world: CardWorld, column: str) -> None:
    world.store(NS, "team-chat", "s_1", **STORED)
    await catalog_admin.blank_card(world.sources["team-chat"])
    (row,) = world.written()
    assert (row["source_id"], row["card_key"]) == ("s_1", "team-chat")
    assert row[column] == CARD_DEFAULTS[column]


async def test_a_removed_source_with_no_card_writes_nothing(world: CardWorld) -> None:
    world.store(NS, "team-chat", "s_old", **STORED)
    await catalog_admin.blank_card(world.sources["team-chat"])
    assert world.written() == []
