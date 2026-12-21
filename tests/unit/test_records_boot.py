"""The first boot's copy of the keyed records into Postgres heads, and the reconcile after
a restore (server/memory/app/records_boot.py): a key ClickHouse holds two active records
of keeps the newest as its head and closes the other, a row Postgres cannot store stays
in ClickHouse, and the reconcile sends a head the projection lacks again and closes an
active record no head holds. The statements run against both stores in
tests/integration/test_records_writers_pg.py."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from server.core import mode_steps
from server.erasure.domain.scopes import Unfinished
from server.memory.app import records_boot
from server.memory.store import pg_records, records_copy

AT = datetime(2026, 3, 1, 12, 0, 0)
LATER = datetime(2026, 3, 2, 12, 0, 0)


def _row(rid: int, key: str = "vendor:acme", *, version: int = 1, **over: Any) -> dict[str, Any]:
    row = {
        "record_id": str(UUID(int=rid)),
        "org": "acme",
        "namespace": "team",
        "schema_id": str(UUID(int=7)),
        "schema_name": "vendor",
        "memory_key": key,
        "memory_id": None,
        "identity_agent": "agent-1",
        "user_id": "u1",
        "session_id": "-",
        "record_json": "{}",
        "status": "active",
        "valid_at": AT,
        "valid_to": None,
        "version": version,
        "created_at": AT,
        "updated_at": AT,
        "tombstoned_at": None,
    }
    return row | over


async def _page(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], last: Any
) -> tuple[mode_steps.Page, list[Any]]:
    copied: list[Any] = []

    async def copy_heads_page(after: Any, *, ch: Any) -> Any:
        copied.append(after)
        return rows, last

    async def copy_heads(conn: Any, heads: Any, closed: Any) -> int:
        copied.append((heads, closed))
        return len(heads)

    monkeypatch.setattr(records_copy, "copy_heads_page", copy_heads_page)
    monkeypatch.setattr(records_copy, "copy_heads", copy_heads)
    step = records_boot.heads_step(None, Unfinished())
    page = await step.page(json.dumps(["acme", "team", "vendor", "k\x00"]))
    return page, copied


async def test_a_key_with_two_active_records_keeps_the_newest_and_closes_the_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    newest = _row(2, version=9, valid_at=LATER)
    older = _row(1, version=5)
    page, copied = await _page(monkeypatch, [newest, older, _row(3, "vendor:beta")], None)
    # The cursor is JSON text, which holds a NUL that jsonb refuses.
    assert copied[0] == ["acme", "team", "vendor", "k\x00"]
    assert await page.insert(None) == 2
    heads, closed = copied[1]
    assert [h["record_id"] for h in heads] == [newest["record_id"], str(UUID(int=3))]
    (gone,) = closed
    assert (gone["record_id"], gone["status"], gone["valid_to"]) == (
        older["record_id"],
        "superseded",
        LATER,
    )
    assert gone["version"] > older["version"]
    assert page.last is None


async def test_a_key_postgres_cannot_store_stays_in_clickhouse(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    page, copied = await _page(
        monkeypatch, [_row(1, "vendor:\x00"), _row(2, "vendor:beta")], ("acme", "team", "v", "b")
    )
    await page.insert(None)
    heads, closed = copied[1]
    assert [h["memory_key"] for h in heads] == ["vendor:beta"] and closed == []
    assert json.loads(page.last) == ["acme", "team", "v", "b"]
    assert "cannot store" in caplog.text


async def test_a_field_row_postgres_cannot_store_stays_in_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    field = {
        "org": "acme",
        "namespace": "team",
        "record_id": str(UUID(int=1)),
        "field_name": "rating",
        "field_type": "number",
        "value_state": "value",
    }
    kept: list[Any] = []

    async def copy_fields_page(after: Any, *, ch: Any) -> Any:
        return [field, {**field, "field_name": "r\x00"}], None

    async def copy_fields(conn: Any, rows: Any) -> int:
        kept.extend(rows)
        return len(rows)

    monkeypatch.setattr(records_copy, "copy_fields_page", copy_fields_page)
    monkeypatch.setattr(records_copy, "copy_fields", copy_fields)
    page = await records_boot.fields_step(None, Unfinished()).page(None)
    assert await page.insert(None) == 1 and kept == [field]


def test_the_reconcile_sends_a_missing_head_again_and_closes_what_no_head_holds() -> None:
    """A head the projection holds no active row of goes again with the newest version
    the projection holds of its record; an active record of a key whose head is another
    record is superseded, and one of a key with no head retired."""
    held = pg_records.Prior(_row(1, valid_at=LATER), [])
    shown = pg_records.Prior(_row(4, "vendor:shown"), [])
    heads = {("vendor", "vendor:acme"): held, ("vendor", "vendor:shown"): shown}
    active = [_row(2, version=3), _row(3, "vendor:gone"), _row(4, "vendor:shown")]
    stale, closing = records_boot._repairs(heads, active, {str(UUID(int=1)): 7})
    assert stale == [(held, 7)]
    # Each with the head its key had, which the repair checks again under the key's lock.
    assert [(r["record_id"], r["status"], seen) for r, seen in closing] == [
        (str(UUID(int=2)), "superseded", held.record["record_id"]),
        (str(UUID(int=3)), "tombstoned", None),
    ]
    assert closing[0][0]["valid_to"] == LATER and closing[1][0]["tombstoned_at"] is not None


async def test_a_dry_run_before_the_copy_steps_passed_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def open_steps(names: list[str]) -> list[str]:
        assert names == list(records_boot.STEPS)
        return names[:1]

    async def no_read(*a: Any, **k: Any) -> Any:
        raise AssertionError("nothing is read before the copy steps passed")

    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    monkeypatch.setattr(records_copy, "head_keys_since", no_read)
    assert await records_boot.reconcile_after_restore(AT, apply=False, ch=None) == (0, 0)


def test_the_copy_steps_run_after_the_record_schemas_and_before_the_shared_copy() -> None:
    from server import boot

    names = list(boot.MODE_STEPS)
    at = names.index("heads_copied:record_schemas") + 1
    assert names[at : at + 2] == list(records_boot.STEPS)
    # Other copies may run between them and the shared steps, which end the list
    # (test_shared_boot_copy.py).
    assert names.index("shared_copy") > at + 1
