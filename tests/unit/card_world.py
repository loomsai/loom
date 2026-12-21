"""A source card's world for unit tests: the card table as rows by key behind a recording
ClickHouse, the registry's one source, the fleet, the admin check and the sources lease,
with a namespace admin acting.

    async def test_x(world: CardWorld) -> None:
        world.store(NS, "team-chat", "s_1", description="...")
        await catalog_admin.update_card(world.sources["team-chat"], update(tags=[...]))
        (row,) = world.written()
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from server.auth import machines
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import catalog_admin
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store.catalog import TABLE_CARDS
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "support"


def src(**over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "team-chat",
        "kind": "slack",
        "source_id": "s_1",
    }
    return KnowledgeSource(**(fields | over))


def update(**fields: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="team-chat", **fields)


class CardWorld:
    """The card table as rows by key, the registry's one source, and the fleet."""

    def __init__(self) -> None:
        self.cards: dict[tuple[str, str, str], dict[str, Any]] = {}  # (ns, key, source id)
        self.sources: dict[str, KnowledgeSource] = {"team-chat": src()}
        self.fleet_ready = True
        self.admin = True
        self.leases: list[str] = []
        # The namespaces the acting caller does not reach.
        self.unreached: set[str] = set()
        self.names_read = 0
        self.ch = RecordingCH()

    def store(self, namespace: str, key: str, source_id: str, **columns: Any) -> None:
        row = catalog_store.card_row(
            None, ORG, namespace, key, source_id=source_id, changes=columns, actor="a", version=1
        )
        self.cards[(namespace, key, source_id)] = dict(row)

    def written(self) -> list[dict[str, Any]]:
        return self.ch.inserted(TABLE_CARDS)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[CardWorld]:
    w = CardWorld()

    def cards(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # One namespace's (key, source id) pairs, or (namespace, key, source id) across them.
        ns = params.get("ns")
        keys = [(ns, *k) if ns is not None else tuple(k) for k in params["keys"]]
        return [dict(w.cards[k]) for k in keys if k in w.cards]

    def version(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"v": 2}]

    w.ch.on("max(version)", version).on(f"FROM {TABLE_CARDS} FINAL", cards)
    w.ch.install(monkeypatch)
    real_insert = w.ch.insert

    async def insert(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        await real_insert(table, rows, **kw)
        for r in rows:
            w.cards[(r["namespace"], r["card_key"], r["source_id"])] = dict(r)

    monkeypatch.setattr(w.ch, "insert", insert)

    async def fleet_at(_ch: Any, migration: int) -> bool:
        assert migration == catalog_admin.CATALOG_CARDS_MIGRATION
        return w.fleet_ready

    async def row_in_scope(org: str, namespace: str, role: Any) -> bool:
        return w.admin

    async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return w.sources.get(name)

    async def list_sources(org: str, namespace: str) -> list[KnowledgeSource]:
        w.names_read += 1
        return list(w.sources.values())

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        return namespace not in w.unreached

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        w.leases.append(namespace)
        yield

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(catalog_admin.authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(catalog_admin.store, "get_source", get_source)
    monkeypatch.setattr(catalog_admin.store, "list_sources", list_sources)
    monkeypatch.setattr(catalog_admin.lifecycle.namespace_lifecycle.authz, "row_reach", row_reach)
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    with acting_as(principal("admin", org=ORG, namespaces=(NS,), subject="sa:admin")):
        yield w
