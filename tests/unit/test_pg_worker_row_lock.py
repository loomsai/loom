"""A held worker authority row refuses at once, as the store's own error."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import asyncpg
import pytest

from server.knowledge.store import pg_worker_row_lock
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy, fetchrow_for_share


@pytest.fixture(autouse=True)
def authority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg_worker_row_lock.pg, "enabled", lambda: True)


@pytest.mark.asyncio
async def test_a_held_row_is_the_store_s_busy_error() -> None:
    conn = Mock(
        is_in_transaction=Mock(return_value=True),
        fetchrow=AsyncMock(side_effect=asyncpg.LockNotAvailableError("held")),
    )
    with pytest.raises(WorkerRowBusy):
        await fetchrow_for_share(conn, "SELECT 1 FROM loom.t WHERE k = $1", "k")
    conn.fetchrow.assert_awaited_once_with(
        "SELECT 1 FROM loom.t WHERE k = $1 FOR SHARE NOWAIT", "k"
    )


@pytest.mark.asyncio
async def test_a_free_row_comes_back_and_no_lock_is_taken_outside_a_transaction() -> None:
    row = {"k": "k"}
    conn = Mock(is_in_transaction=Mock(return_value=True), fetchrow=AsyncMock(return_value=row))
    assert await fetchrow_for_share(conn, "SELECT k FROM loom.t", "k") is row
    conn.is_in_transaction.return_value = False
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await fetchrow_for_share(conn, "SELECT k FROM loom.t", "k")
    assert conn.fetchrow.await_count == 1


@pytest.mark.asyncio
async def test_no_lock_is_taken_without_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg_worker_row_lock.pg, "enabled", lambda: False)
    conn = Mock(is_in_transaction=Mock(return_value=True), fetchrow=AsyncMock())
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await fetchrow_for_share(conn, "SELECT k FROM loom.t", "k")
    conn.fetchrow.assert_not_awaited()
