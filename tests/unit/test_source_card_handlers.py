"""A source's card through the source ops' handlers: a connected or crawl add refuses card
fields and writes nothing, a shared add writes its card under the add's lease before the
source row and answers it, and an add's or an update's audit row names the card fields and
the grade, never a text. Over the in-memory registry of the source ops' tests."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import BadConfigError
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import sources as app
from server.knowledge.store import catalog as catalog_store
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

TEXT = "Holds the design decks of the platform team, not drafts"


@pytest.fixture
def cards(monkeypatch: pytest.MonkeyPatch, fake: _Store) -> list[tuple[Any, ...]]:
    """Every card written and source row inserted, in order, with the leases taken before
    each card write; the fleet runs the card table's migration."""
    events: list[tuple[Any, ...]] = []

    async def write_card(row: Any, **_: Any) -> None:
        events.append(("card", row["source_id"], row["tags"], tuple(fake.leases)))

    insert = fake.insert_source

    async def insert_source(src: Any) -> None:
        events.append(("source", src.source_id))
        await insert(src)

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(catalog_store, "write_card", write_card)
    monkeypatch.setattr(fake, "insert_source", insert_source)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return events


@pytest.mark.parametrize("mode", ["connected", "crawl"])
def test_a_connected_or_crawl_add_refuses_card_fields_and_writes_nothing(
    fake: _Store, cards: list[tuple[Any, ...]], mode: str
) -> None:
    with pytest.raises(BadConfigError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(credential_mode=mode, description=TEXT)))
    assert e.value.extra["reason"] == "card_after_add"
    assert "knowledge.source.update" in str(e.value)
    assert fake.rows == {} and cards == []


def test_a_shared_add_writes_its_card_under_the_lease_before_the_source_row(
    fake: _Store, cards: list[tuple[Any, ...]]
) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(tags=["team:design"])))
    source_id = fake.rows[(ORG, NS, "design-decks")].source_id
    (card, inserted) = cards
    assert card[:3] == ("card", source_id, ["team:design"])
    assert app._sources_lease_name(ORG, NS) in card[3]
    assert inserted == ("source", source_id)
    assert out.card is not None and out.card.tags == ["team:design"]


def test_a_dry_run_add_answers_the_card_and_writes_nothing(
    fake: _Store, cards: list[tuple[Any, ...]]
) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(tags=["team:design"], dry_run=True)))
    assert out.card is not None and out.card.tags == ["team:design"]
    assert fake.rows == {} and cards == []


def test_a_card_updates_audit_row_names_the_fields_and_the_grade_and_no_text() -> None:
    body = KnowledgeSourceUpdateInput(
        org=ORG,
        namespace=NS,
        name="design-decks",
        description=TEXT,
        tags=["team:design"],
        authority="primary",
    )
    row = app.source_update_audit_subject(body, {"name": "design-decks", "card": {}})
    assert row == {
        "org": ORG,
        "namespace": NS,
        "name": "design-decks",
        "card": ["authority", "description", "tags"],
        "authority": "primary",
    }
    plain = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="d", item_descriptions={})
    assert "authority" not in app.source_update_audit_subject(plain, {"name": "d"})


def test_a_shared_adds_audit_row_names_the_card_fields_and_the_grade_and_no_text(
    fake: _Store, cards: list[tuple[Any, ...]]
) -> None:
    """Fails when a grade set at add time leaves no audit trace, as one set by an update
    does."""
    body = _add(description=TEXT, tags=["team:design"], authority="primary")
    out = asyncio.run(app.handle_knowledge_source_add(body))
    row = app.source_add_audit_subject(body, out.model_dump())
    assert (row["card"], row["authority"]) == (["authority", "description", "tags"], "primary")
    assert TEXT not in str(row)
    plain = _add(name="plain-decks")
    plain_row = app.source_add_audit_subject(
        plain, asyncio.run(app.handle_knowledge_source_add(plain)).model_dump()
    )
    assert "card" not in plain_row and "authority" not in plain_row
