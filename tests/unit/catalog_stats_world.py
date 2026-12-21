"""The stores `catalog_stats.refresh` reads and writes, faked for unit tests: the source's
sync state, its copies counted per item and access list, its newest clocks row and the
rows a refresh writes, and the time it reads (`Stores.now`).

    def test_x(stores: Stores) -> None:
        stores.detail = {"status": "ok", "last_synced_at": ...}
        await catalog_stats.refresh(source())
        assert stores.clocks()["clocks"]["content"]["state"] == "current"
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import catalog_stats
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings

ORG, NS = "acme", "support"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)


def source(**over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "chat",
        "kind": "slack",
        "source_id": "src-chat",
        "items": [
            {"type": "channel", "id": "C1", "name": "general"},
            {"type": "channel", "id": "C2", "name": "random"},
        ],
    }
    return KnowledgeSource(**(fields | over))


@dataclass
class Stores:
    detail: dict[str, Any] = field(default_factory=dict)
    newest: tuple[datetime, str] | None = None  # the source's newest clocks row
    groups: list[dict[str, Any]] = field(default_factory=list)
    mark: str = "7:70"  # each source's copies' mark
    marks: dict[str, str] = field(default_factory=dict)  # ownership tag: another mark
    listed_at: datetime | None = None
    written: list[dict[str, Any]] = field(default_factory=list)
    state_reads: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    count_reads: list[dict[str, Any]] = field(default_factory=list)
    lags: list[tuple[str, float]] = field(default_factory=list)
    now: datetime = NOW  # the time a refresh reads (`catalog_stats.utc_now`)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Stores:
        async def newest_clocks_of(org: str, namespaces: Any, ids: Any) -> Any:
            [ns], [sid] = namespaces, ids
            return {(ns, sid): self.newest} if self.newest else {}

        async def read_states(org: str, namespace: str, sources: dict[str, str]) -> Any:
            self.state_reads.append((namespace, dict(sources)))
            name = next(iter(sources))
            return {name: {"detail": json.dumps(self.detail)}}

        async def copies_marks(org: str, namespace: str, tags: Any) -> dict[str, str]:
            return {t: self.marks.get(t, self.mark) for t in tags}

        async def count_rows(org: str, namespace: str, **kw: Any) -> Any:
            self.count_reads.append({"namespace": namespace, **kw})
            [tag], [actor] = kw["tags"], kw["actors"]
            return [{**g, "owner_tag": tag, "actor": actor} for g in self.groups]

        async def listings(org: str, keys: Any) -> Any:
            return [{"started_at": self.listed_at}] if self.listed_at else []

        async def write_stats(rows: Any) -> None:
            self.written.extend(dict(r) for r in rows)

        store = catalog_stats.catalog_store
        monkeypatch.setattr(store, "newest_clocks_of", newest_clocks_of)
        monkeypatch.setattr(store, "copies_marks", copies_marks)
        monkeypatch.setattr(store, "count_rows", count_rows)
        monkeypatch.setattr(store, "write_stats", write_stats)
        monkeypatch.setattr(catalog_stats.source_store, "read_states", read_states)
        monkeypatch.setattr(catalog_stats.access_store, "listings", listings)
        monkeypatch.setattr(
            catalog_stats, "record_source_clock_lag", lambda c, s: self.lags.append((c, s))
        )
        monkeypatch.setattr(catalog_stats, "utc_now", lambda: self.now)
        return self

    def rows(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.written if r["kind"] == kind]

    def clocks(self) -> dict[str, Any]:
        [row] = self.rows("clocks")
        return json.loads(row["body"])

    def refreshed(self, at: datetime) -> None:
        """The clocks row the last refresh wrote stands as the newest, written at `at`."""
        [row] = self.rows("clocks")
        self.newest = (at, row["body"])
        self.written.clear()


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Stores:
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(settings, "knowledge_source_deletion_lag_max_seconds", 86_400)
    return Stores().install(monkeypatch)
