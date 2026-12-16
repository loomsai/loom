"""A namespace's `user_corrections` switch on the registry row: `namespace.register` keeps
the stored value when the call omits it and turns it off only once every live replica runs
the migration that adds the column, `namespace.get` and `namespace.list` serve it, and the
fleet constant names that migration."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import AuthInsufficientError, OverloadedError
from server.identity.api.models import (
    NamespaceGetInput,
    NamespaceListInput,
    NamespaceRegisterInput,
)
from server.identity.app import namespace as h
from server.identity.app.capture_switches import USER_CORRECTIONS
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.knowledge.api.models_anchors import DocumentRulesOut
from server.memory.domain import user_corrections as uc
from tests.unit.test_namespace_curator_mode import _Reads, _stored
from tests.unit.test_namespace_register_preserve import _CH, _existing

NOW = datetime(2026, 9, 28, 12, 0, 0)


def test_the_fleet_constant_names_the_migration_file() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    root = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    (path,) = root.glob(f"{uc.MIGRATION:03d}_*.sql")
    assert path.name.endswith("_memory_user_corrections.sql")
    assert "ADD COLUMN IF NOT EXISTS `user_corrections`" in path.read_text()


def _row(existing: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
    inp = NamespaceRegisterInput(org="o", namespace="n", owner_email="o@x", **kw)
    return h.registry_row(inp, existing, NOW)


def test_none_keeps_the_stored_value() -> None:
    assert _row(None)["user_corrections"] is None
    assert _row(_existing(user_corrections=False))["user_corrections"] is False
    assert _row(_existing(user_corrections=False), user_corrections=True)["user_corrections"]
    assert _row(_existing(), user_corrections=False)["user_corrections"] is False


class _Fleet:
    """`fleet_at` answered with `ready`, each migration it is asked about kept."""

    def __init__(self) -> None:
        self.ready = False
        self.asked: list[int] = []

    async def fleet_at(self, ch: Any, migration: int) -> bool:
        self.asked.append(migration)
        return self.ready


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    from server.auth import machines

    seen = _Fleet()
    monkeypatch.setattr(machines, "fleet_at", seen.fleet_at)
    monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: "o@x")
    return seen


async def _register(monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any], **kw: Any) -> _CH:
    ch = _CH(stored)
    monkeypatch.setattr(h, "get_client", lambda: ch)
    await h.handle_namespace_register(
        NamespaceRegisterInput(
            org="o", namespace="n", owner_email="o@x", tags=[AUTO_REGISTER_TAG], **kw
        )
    )
    return ch


async def test_register_refuses_until_fleet_at(
    monkeypatch: pytest.MonkeyPatch, fleet: _Fleet
) -> None:
    stored = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], user_corrections=None)
    with pytest.raises(OverloadedError, match="user_corrections") as refused:
        await _register(monkeypatch, stored, user_corrections=False)
    assert refused.value.extra == {"retry_after_s": 30} and fleet.asked == [uc.MIGRATION]
    # The fleet at the migration: the change is written.
    fleet.ready = True
    ch = await _register(monkeypatch, stored, user_corrections=False)
    [(_, [row])] = ch.inserts
    assert row["user_corrections"] is False
    # Omitting the field, or sending the stored value, asks nothing of the fleet.
    fleet.asked.clear()
    fleet.ready = False
    off = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], user_corrections=False)
    [(_, [kept])] = (await _register(monkeypatch, off)).inserts
    [(_, [same])] = (await _register(monkeypatch, off, user_corrections=False)).inserts
    assert kept["user_corrections"] is same["user_corrections"] is False and fleet.asked == []


@pytest.mark.parametrize("stored", [None, False, True])
async def test_register_turns_counting_on_mid_rollout(
    monkeypatch: pytest.MonkeyPatch, fleet: _Fleet, stored: bool | None
) -> None:
    """An older build's rewrite resets the column to NULL, which counts: a `true` it cannot
    undo is written at once, over any stored value."""
    row = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], user_corrections=stored)
    [(_, [written])] = (await _register(monkeypatch, row, user_corrections=True)).inserts
    assert written["user_corrections"] is True and fleet.asked == []


async def test_a_created_namespace_waits_only_to_turn_counting_off(fleet: _Fleet) -> None:
    def sent(on: bool) -> NamespaceRegisterInput:
        return NamespaceRegisterInput(
            org="o", namespace="n", owner_email="o@x", user_corrections=on
        )

    await USER_CORRECTIONS.admit(sent(True), None, ch=None)
    assert fleet.asked == []
    with pytest.raises(OverloadedError, match="user_corrections"):
        await USER_CORRECTIONS.admit(sent(False), None, ch=None)
    assert fleet.asked == [uc.MIGRATION]


async def test_non_admin_cannot_change(monkeypatch: pytest.MonkeyPatch, fleet: _Fleet) -> None:
    """An existing namespace takes a change from its admins only (the register's own rule),
    and the refusal comes before the fleet is asked."""

    async def not_admin(*_a: Any, **_k: Any) -> None:
        raise AuthInsufficientError("only an admin of 'n' may update it")

    monkeypatch.setattr(h, "require_admin_of_existing", not_admin)
    stored = _existing(owner_email="someone@x", tags=[], user_corrections=None)
    ch = _CH(stored)
    monkeypatch.setattr(h, "get_client", lambda: ch)
    with pytest.raises(AuthInsufficientError):
        await h.handle_namespace_register(
            NamespaceRegisterInput(
                org="o", namespace="n", owner_email="someone@x", user_corrections=False
            )
        )
    assert ch.inserts == [] and fleet.asked == []


async def test_get_and_list_return_column(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_types(org: str, namespace: str) -> list[dict[str, Any]]:
        return []

    async def _no_guide(org: str, namespaces: list[str]) -> dict[str, Any]:
        return {}

    async def _every_collection(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    async def _no_rules(org: str, namespace: str) -> DocumentRulesOut:
        return DocumentRulesOut(namespace=namespace)

    monkeypatch.setattr("server.memory.app.namespace_types.list_type_configs", _no_types)
    monkeypatch.setattr(h.document_rules, "served_of", _no_rules)
    monkeypatch.setattr(h.namespace_guides, "summaries", _no_guide)
    monkeypatch.setattr("server.auth.context.collection_clause", _every_collection)
    for stored, served in ((None, None), (0, False), (1, True)):
        reads = _Reads(_stored(user_corrections=stored))
        monkeypatch.setattr(h, "get_client", lambda reads=reads: reads)
        got = await h.handle_namespace_get(NamespaceGetInput(org="o", namespace="n"))
        listed = await h.handle_namespace_list(NamespaceListInput(org="o"))
        assert got.user_corrections is served and listed.rows[0].user_corrections is served
        assert all("user_corrections" in sql for sql in reads.statements)
