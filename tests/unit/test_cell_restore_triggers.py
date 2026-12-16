"""Trigger repair after a restore names the defects a rerun meets again as definite."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.cli import cell_restore_pg as local
from server.cli import cell_restore_triggers as triggers
from server.core import cell_triggers


async def test_a_tampered_first_guard_is_a_definite_refusal(monkeypatch):
    defect = cell_triggers.Defect(
        "function", "loom.cell_first_immutable() has a body or settings no migration writes"
    )
    monkeypatch.setattr(triggers.apg, "lock_held", AsyncMock(return_value=True))
    monkeypatch.setattr(triggers.pg_migrate, "lock", AsyncMock())
    monkeypatch.setattr(triggers.local, "schema_current", AsyncMock(return_value=True))
    monkeypatch.setattr(triggers, "_tables", AsyncMock())
    monkeypatch.setattr(cell_triggers, "missing", AsyncMock(return_value=[]))
    monkeypatch.setattr(cell_triggers, "first_missing", AsyncMock(return_value=[defect]))
    with pytest.raises(local.NotRestored, match="no migration writes"):
        await triggers.repair(object(), {"cell": "c1", "is_first": True})


async def test_a_missing_backstop_precondition_is_a_definite_refusal(monkeypatch):
    monkeypatch.setattr(triggers.apg, "lock_held", AsyncMock(return_value=True))
    monkeypatch.setattr(cell_triggers, "ensure", AsyncMock())
    monkeypatch.setattr(triggers.cell, "read_state", AsyncMock(return_value="partial"))
    monkeypatch.setattr(cell_triggers, "planned_tables", AsyncMock(return_value=["tenancy"]))
    monkeypatch.setattr(
        cell_triggers,
        "ensure_restore_missing_own_table",
        AsyncMock(side_effect=RuntimeError("require exactly first/mode with own absent")),
    )
    with pytest.raises(local.NotRestored, match="first/mode with own absent"):
        await triggers._tables(object(), {"cell": "c1", "is_first": True})
