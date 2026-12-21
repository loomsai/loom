"""An op's audit row does not hold up the call's answer: a ClickHouse server is sent
the row with `wait_for_async_insert = 0`, and chDB, which has no async insert queue,
writes it in a task (awaited past a bound of tasks in flight)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.observability import audit
from server.observability.consumer import set_current_consumer
from server.settings import settings
from server.transport import post_rows


class _Store:
    """Keeps each insert's table, rows and settings; holds every insert until `open`
    is set."""

    def __init__(self, *, held: bool = False) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.started = 0
        self.open = asyncio.Event()
        if not held:
            self.open.set()

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.started += 1
        await self.open.wait()
        self.inserts.append((table, rows, kw["settings"]))


def _op() -> SimpleNamespace:
    return SimpleNamespace(
        name="grants.create",
        budget_p99_ms=1000,
        audit=True,
        idempotent=False,
        row_scoped=False,
        audit_namespace=None,
        audit_subject=lambda body, response: {"grantee": "bob", "id": response["id"]},
    )


async def _rows(op: SimpleNamespace) -> None:
    """The transport's rows, written in a request's context: its own task, so the token
    and consumer it sets end with it."""

    async def request() -> None:
        current_auth_var.set(SimpleNamespace(token_id="jti-1"))
        set_current_consumer("claude-code")
        await post_rows.post_handler_rows(
            op,
            transport="http",
            request_id="req-1",
            org="acme",
            namespace="team",
            agent="-",
            actor="human:alice",
            input_obj=SimpleNamespace(),
            elapsed_ms=3,
            response_body={"id": "g1"},
            idem=(None, None),
            replay_headers={},
        )

    await asyncio.create_task(request())


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    kept = _Store()
    monkeypatch.setattr(audit, "get_client", lambda: kept)
    return kept


def _check_row(store: _Store) -> None:
    ((table, (row,), sent),) = store.inserts
    assert table == "loom.audit_log"
    assert (sent["async_insert"], sent["wait_for_async_insert"]) == (1, 0)
    # Flushed within a waited insert's window: the row lands as soon as a waited one would.
    assert sent["async_insert_busy_timeout_max_ms"] == settings.ch_batched_insert_wait_max_ms
    assert (row["event_type"], row["org"], row["namespace"], row["actor"]) == (
        "grants.create",
        "acme",
        "team",
        "human:alice",
    )
    assert (row["subject"], row["request_id"]) == ('{"grantee": "bob", "id": "g1"}', "req-1")
    # The request's stamps, though chDB inserts the row in a task after the request ended.
    assert (row["token_id"], row["consumer"]) == ("jti-1", "claude-code")
    assert audit.row_matches_hash(row)


async def test_a_server_is_sent_the_row_without_waiting_for_its_flush(store: _Store) -> None:
    """Fails when the call waits for ClickHouse to write the row's part
    (`wait_for_async_insert = 1`) before it answers."""
    await _rows(_op())
    _check_row(store)


async def test_on_chdb_the_call_answers_before_the_row_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """chDB writes an async insert before it answers, so the row is a task of its own."""
    held = _Store(held=True)
    monkeypatch.setattr(audit, "get_client", lambda: held)
    monkeypatch.setattr(settings, "storage", "chdb")
    await asyncio.wait_for(_rows(_op()), timeout=5)
    assert held.inserts == []
    await asyncio.sleep(0)
    assert held.started == 1, "the row is being written in a task"
    held.open.set()
    assert await audit.drain(timeout_s=5) == 1
    _check_row(held)


async def test_on_chdb_past_the_bound_the_row_is_awaited(
    monkeypatch: pytest.MonkeyPatch, store: _Store
) -> None:
    """A stalled store grows no backlog of tasks: the call waits for its row."""
    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(audit, "_UNAWAITED_TASKS_MAX", 0)
    await _rows(_op())
    _check_row(store)
    assert await audit.drain(timeout_s=0) == 0


async def test_on_chdb_a_failed_row_is_counted_and_never_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Refusing:
        async def insert(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("insert refused")

    monkeypatch.setattr(audit, "get_client", lambda: _Refusing())
    monkeypatch.setattr(audit, "_dropped", {})
    monkeypatch.setattr(settings, "storage", "chdb")
    await _rows(_op())
    await audit.drain(timeout_s=5)
    assert audit.stats() == {"dropped": 1, "by_event_type": {"grants.create": 1}}
