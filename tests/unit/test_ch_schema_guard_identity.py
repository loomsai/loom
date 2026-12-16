"""The schema guard's ledger refresh runs as the service's own user. A read of a
table a pending migration creates, issued inside `as_analyst`, refreshes the
pending set without the analyst identity: the analyst's grants never cover
`loom._migrations`, so that read would be refused and the guard would fail open
for the rest of the TTL. The read carries the guard's own query tag and no request
`query_id`, whatever the tag of the statement that needed it.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, ch_schema_guard, request_work
from server.core.schema import status as schema_status

_REPO_READ = "SELECT count() AS n FROM loom.memory"


class _Driver:
    """The driver under CHClient: records each statement with its keyword arguments."""

    def __init__(self, ledger: list[str]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._ledger = ledger

    async def query(self, sql: str, **kwargs: Any) -> Any:
        self.calls.append((sql, kwargs))
        if "_migrations" in sql:
            rows = [(name,) for name in self._ledger]
            return SimpleNamespace(result_rows=rows, column_names=["filename"], summary={})
        return SimpleNamespace(result_rows=[(0,)], column_names=["n"], summary={})


def _auth_user(call: dict[str, Any]) -> str | None:
    auth = call.get("transport_settings", {}).get("Authorization")
    if auth is None:
        return None
    return base64.b64decode(auth.removeprefix("Basic ")).decode().split(":", 1)[0]


@pytest.mark.asyncio
async def test_the_schema_guard_reads_the_ledger_outside_the_analyst_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch_schema_guard.schema_guard_reset()
    monkeypatch.setattr(schema_status, "_cache", {"at": 0.0, "value": None})
    driver = _Driver(schema_status.repo_migrations())
    client = ch.CHClient.__new__(ch.CHClient)
    client._client = driver  # type: ignore[assignment]
    monkeypatch.setattr(ch, "get_client", lambda: client)
    with ch.as_analyst("loom_analyst", "pw", {}):
        await client.query_all(_REPO_READ)
    by_sql = {sql: kwargs for sql, kwargs in driver.calls}
    assert _auth_user(by_sql[_REPO_READ]) == "loom_analyst"
    ledger = next(kwargs for sql, kwargs in driver.calls if "_migrations" in sql)
    assert _auth_user(ledger) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("task_tag", ["memory.search req-1", "worker.sweep", ""])
async def test_the_schema_guard_reads_the_ledger_under_its_own_tag(
    monkeypatch: pytest.MonkeyPatch, task_tag: str
) -> None:
    """Fails when `system.query_log` lists the ledger read under the request, worker pass
    or untagged caller whose statement found the pending set stale, when the read takes a
    statement number from the request, or when the task's tag is not back after it."""
    ch_schema_guard.schema_guard_reset()
    monkeypatch.setattr(schema_status, "_cache", {"at": 0.0, "value": None})
    driver = _Driver(schema_status.repo_migrations())
    client = ch.CHClient.__new__(ch.CHClient)
    client._client = driver  # type: ignore[assignment]
    monkeypatch.setattr(ch, "get_client", lambda: client)
    with request_work.bind(request_work.RequestWork()), ch.query_tag(task_tag):
        await client.query_all(_REPO_READ)
        assert ch.current_query_tag() == task_tag
    (ledger_sql, ledger), (read_sql, read) = (
        (sql, kwargs.get("settings") or {}) for sql, kwargs in driver.calls
    )
    assert "_migrations" in ledger_sql and read_sql == _REPO_READ
    assert ledger["log_comment"] == "ch.schema_guard"
    assert "query_id" not in ledger
    # The test module is no server code, so a statement sent under no tag names no caller.
    assert read.get("log_comment") == (task_tag or None)
    if task_tag == "memory.search req-1":
        assert read["query_id"].startswith("req-1:1:")
    else:
        assert "query_id" not in read
