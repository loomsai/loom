"""`collection.settings_set` changes a collection's archive alone: it is an audited admin
op, refuses a call that sets nothing and a namespace that is no collection, writes nothing
for an unchanged value, and the row it writes carries every other column of the row it
read; a later `collection.budget_set` keeps the archive under either authority."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import ValidationError
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import collection_settings as h
from server.identity.app import namespace_lifecycle
from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS

ON = date(2026, 1, 31)


def test_the_op_is_an_audited_admin_write() -> None:
    op = {op.name: op for op in ALL_OPERATIONS}["collection.settings_set"]
    assert op.required_role == Role.ADMIN and op.audit and op.idempotent
    assert not op.skip_namespace_authz and not op.deployment_scoped


class Store:
    def __init__(self) -> None:
        self.held = False
        self.writes: list[dict[str, Any]] = []
        self.row: dict[str, Any] | None = {
            "org": "o",
            "namespace": "col-a",
            "kind": "collection",
            "active": True,
            "archived_on": None,
            "preferred_namespaces": [],
            "archived_down_rank_factor": None,
            "daily_cost_cap_usd": 2.0,
            "daily_user_cost_cap_usd": 0.0,
            "budget_alert_inbox": "",
            "updated_at": datetime(2026, 1, 2),
            "title": "Plans",
            "future_column": {"must": "remain"},
        }

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        assert self.held and table == "loom.namespaces"
        [row] = rows
        self.writes.append(dict(row))
        self.row = dict(row)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()

    @asynccontextmanager
    async def held(org: str, ns: str) -> Any:
        s.held = True
        try:
            yield
        finally:
            s.held = False

    async def fetch(org: str, ns: str, **kw: Any) -> dict[str, Any] | None:
        assert s.held and (org, ns) == ("o", "col-a")
        return dict(s.row) if s.row else None

    async def live(org: str, ns: str, **kw: Any) -> dict[str, Any] | None:
        return {"namespace": ns}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration == namespace_lifecycle.LIFECYCLE_MIGRATION

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        return namespace != "col-hidden"

    monkeypatch.setattr(h, "account_change", held)
    monkeypatch.setattr(h.namespaces_repo, "fetch_row", fetch)
    monkeypatch.setattr(h.collections_repo, "fetch", live)
    monkeypatch.setattr(h, "get_client", lambda: s)
    monkeypatch.setattr("server.core.ch.get_client", lambda: s)
    monkeypatch.setattr(h, "naive_utc_now_seconds", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(namespace_lifecycle.authz, "row_reach", row_reach)
    return s


def request(namespace: str = "col-a", **fields: Any) -> CollectionSettingsSetInput:
    return CollectionSettingsSetInput(org="o", namespace=namespace, **fields)


async def test_no_field_is_refused(store: Store) -> None:
    with pytest.raises(ValidationError, match="supply at least one collection setting"):
        await h.handle_collection_settings_set(request())
    with pytest.raises(ValidationError, match="supply at least one collection setting"):
        await h.handle_collection_settings_set(request(preferred_namespaces=None))
    assert store.writes == []


@pytest.mark.parametrize("namespace", ["team-a", "col-me-o"])
async def test_a_namespace_that_is_no_shared_collection_is_refused(
    store: Store, namespace: str
) -> None:
    with pytest.raises(ValidationError, match="require a non-personal collection"):
        await h.handle_collection_settings_set(request(namespace, archived_on=ON))
    assert store.writes == []


async def test_the_row_written_carries_every_other_column(store: Store) -> None:
    before = dict(store.row or {})
    out = await h.handle_collection_settings_set(
        request(
            archived_on=ON,
            preferred_namespaces=["col-b", "col-hidden"],
            archived_down_rank_factor=0.1,
        )
    )
    (written,) = store.writes
    assert {k: v for k, v in written.items() if k not in namespace_lifecycle.FIELDS} == {
        **{k: v for k, v in before.items() if k not in namespace_lifecycle.FIELDS},
        "updated_at": datetime(2026, 1, 2),  # never moved back
    }
    assert written["archived_on"] == ON
    assert written["preferred_namespaces"] == ["col-b", "col-hidden"]
    assert out.changed and out.archived_on == ON
    assert out.preferred_namespaces == ["col-b"]  # only those the caller reaches
    assert out.archived_down_rank_factor == 0.1


async def test_an_unchanged_value_writes_nothing(store: Store) -> None:
    await h.handle_collection_settings_set(request(archived_down_rank_factor=0.1))
    out = await h.handle_collection_settings_set(request(archived_down_rank_factor=0.1))
    assert not out.changed and len(store.writes) == 1


async def test_an_explicit_null_clears_the_date(store: Store) -> None:
    await h.handle_collection_settings_set(request(archived_on=ON))
    out = await h.handle_collection_settings_set(request(archived_on=None))
    assert out.changed and out.archived_on is None and store.writes[-1]["archived_on"] is None


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_budget_write_keeps_the_archive(
    store: Store, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when `collection.budget_set`, under either authority, writes the collection's
    row without the archive `collection.settings_set` stored."""
    from types import SimpleNamespace

    from server.auth import namespace_rows
    from server.identity.api.models_collections import CollectionBudgetSetInput
    from server.identity.app import collection_budgets

    archive = {
        "archived_on": ON,
        "preferred_namespaces": ["col-b"],
        "archived_down_rank_factor": 0.25,
    }
    await h.handle_collection_settings_set(request(**archive))
    monkeypatch.setattr(collection_budgets, "account_change", h.account_change)
    monkeypatch.setattr(collection_budgets, "get_client", lambda: store)
    monkeypatch.setattr(collection_budgets, "naive_utc_now_seconds", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(collection_budgets.budget, "forget", lambda org, namespace: None)
    if postgres:

        async def change_all(org: str, namespaces: list[str], edit: Any, **kw: Any) -> Any:
            # the head row read under its lock, edited and written back
            new = edit(dict(store.row or {}))
            store.writes.append(new)
            store.row = new
            return [new]

        monkeypatch.setattr(namespace_rows, "pg", SimpleNamespace(enabled=lambda: True))
        monkeypatch.setattr(namespace_rows.pg_registry, "change_all", change_all)
    out = await collection_budgets.handle_collection_budget_set(
        CollectionBudgetSetInput(org="o", namespace="col-a", daily_cost_cap_usd=5.0)
    )
    written = store.writes[-1]
    assert out.changed and len(store.writes) == 2 and written["daily_cost_cap_usd"] == 5.0
    assert namespace_lifecycle.stored(written) == archive
