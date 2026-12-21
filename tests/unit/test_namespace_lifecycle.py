"""A namespace's archive: a write that sets a lifecycle field waits for every live replica
to run the migration that adds the columns (an unread fleet refuses), a replacement that
names the namespace itself is refused, and `namespace.register` keeps the stored columns
when the fields are left out, clears the date on an explicit null and replaces the list
when one is sent."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError, ValidationError
from server.core.numbers import float32_shown
from server.core.paths import MIGRATIONS_DIR
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import namespace as h
from server.identity.app import namespace_lifecycle

NOW = datetime(2026, 9, 28, 12, 0, 0)
ON = date(2026, 1, 31)
STORED = {"archived_on": ON, "preferred_namespaces": ["ns-b"], "archived_down_rank_factor": 0.25}


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"at": True, "asked": []}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return bool(state["at"])

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return state


def test_the_gate_names_the_migration_that_adds_the_columns() -> None:
    (made,) = MIGRATIONS_DIR.glob(f"{namespace_lifecycle.LIFECYCLE_MIGRATION:03d}_*.sql")
    text = made.read_text()
    for column in namespace_lifecycle.FIELDS:
        assert f"ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `{column}`" in text


async def test_an_unread_or_behind_fleet_refuses_a_lifecycle_write(fleet: dict[str, Any]) -> None:
    fleet["at"] = False
    with pytest.raises(OverloadedError) as e:
        await namespace_lifecycle.admit("ns-a", {"archived_on": ON}, ch=None)
    detail = e.value.to_detail()
    assert detail["reason"] == "rollout_incomplete" and e.value.extra["retry_after_s"] == 30
    assert str(e.value) == machines.ROLLOUT_INCOMPLETE
    assert fleet["asked"] == [namespace_lifecycle.LIFECYCLE_MIGRATION]


async def test_the_fleet_at_the_migration_admits(fleet: dict[str, Any]) -> None:
    await namespace_lifecycle.admit("ns-a", {"preferred_namespaces": ["ns-b"]}, ch=None)
    assert fleet["asked"] == [namespace_lifecycle.LIFECYCLE_MIGRATION]


async def test_a_write_without_a_lifecycle_field_reads_no_fleet(fleet: dict[str, Any]) -> None:
    fleet["at"] = False
    await namespace_lifecycle.admit("ns-a", {}, ch=None)
    assert fleet["asked"] == []


@pytest.mark.parametrize(
    ("names", "message"),
    [
        (["ns-a"], "preferred_namespaces names this namespace itself."),
        (["Not A Name"], "is not a namespace name"),
    ],
)
async def test_a_bad_replacement_is_refused_before_the_fleet(
    fleet: dict[str, Any], names: list[str], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        await namespace_lifecycle.admit("ns-a", {"preferred_namespaces": names}, ch=None)
    assert fleet["asked"] == []


def _row(existing: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
    inp = NamespaceRegisterInput(org="o", namespace="ns-a", owner_email="o@x", **kw)
    return h.registry_row(inp, existing, NOW)


def test_register_keeps_the_stored_columns_when_the_fields_are_left_out() -> None:
    row = _row(
        {**STORED, "tags": [], "conversation_logging_enabled": False},
        description="the team's notes",
    )
    assert {f: row[f] for f in namespace_lifecycle.FIELDS} == STORED


def test_a_fresh_row_is_not_archived() -> None:
    row = _row(None)
    assert {f: row[f] for f in namespace_lifecycle.FIELDS} == {
        "archived_on": None,
        "preferred_namespaces": [],
        "archived_down_rank_factor": None,
    }


def test_an_explicit_null_clears_the_date_and_the_factor_and_a_list_replaces() -> None:
    row = _row(
        {**STORED, "tags": [], "conversation_logging_enabled": False},
        archived_on=None,
        archived_down_rank_factor=None,
        preferred_namespaces=["ns-c", "ns-c", "ns-d"],
    )
    assert row["archived_on"] is None and row["archived_down_rank_factor"] is None
    assert row["preferred_namespaces"] == ["ns-c", "ns-d"]
    assert _row(
        {**STORED, "tags": [], "conversation_logging_enabled": False}, preferred_namespaces=None
    )["preferred_namespaces"] == ["ns-b"]


async def test_a_null_replacement_list_alone_changes_nothing_and_waits_for_no_fleet(
    fleet: dict[str, Any],
) -> None:
    """Fails when `namespace.register` gates a call whose only lifecycle field is
    `preferred_namespaces: null`, which keeps the stored list."""
    fleet["at"] = False
    inp = NamespaceRegisterInput(
        org="o", namespace="ns-a", owner_email="o@x", preferred_namespaces=None
    )
    assert namespace_lifecycle.patch_of(inp) == {}
    await namespace_lifecycle.admit("ns-a", namespace_lifecycle.patch_of(inp), ch=None)
    assert fleet["asked"] == []


def test_a_factor_is_stored_as_float32_and_served_as_it_was_set() -> None:
    row = _row(None, archived_down_rank_factor=0.1)
    assert row["archived_down_rank_factor"] != 0.1  # Float32's nearest value
    assert float32_shown(row["archived_down_rank_factor"]) == 0.1


async def test_served_replacements_are_those_the_caller_reaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    async def row_reach(org: str, namespace: str, role: Any) -> bool | None:
        asked.append(namespace)
        return {"ns-b": True, "ns-c": False}.get(namespace)  # ns-d: unverified

    monkeypatch.setattr(namespace_lifecycle.authz, "row_reach", row_reach)
    reach = namespace_lifecycle.reach_of("o")
    names = ["ns-b", "ns-c", "ns-d"]
    assert await namespace_lifecycle.served_preferred(names, reach) == ["ns-b"]
    # a source is served where its namespace is reached
    refs = ["ns-b/handbook", "ns-c/wiki", "ns-d/notes"]
    assert await namespace_lifecycle.served_preferred(refs, reach) == ["ns-b/handbook"]
    assert asked == names  # each namespace asked once
