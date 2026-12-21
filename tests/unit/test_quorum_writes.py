"""A governance removal's writes (`ch.quorum_writes()`): quorum inserts, retried once with
the active replicas, and a mutation every active replica applied answering as done.

Pure: a fake driver client records what the wrapper hands it."""

from __future__ import annotations

import logging
from typing import Any

import pytest

import server.core.ch as ch_mod

INACTIVE = (
    "Code: 341. DB::Exception: Mutation is not finished because some replicas are inactive "
    "right now: r2. (UNFINISHED) (version 25.3.1.1)"
)


class _Rows:
    def __init__(self, names: list[str], rows: list[list[Any]]) -> None:
        self.column_names = names
        self.result_rows = rows
        self.named_results = lambda: [dict(zip(names, r, strict=True)) for r in rows]


class _Driver:
    def __init__(self, *, insert_errors: list[str] = (), command_error: str = "") -> None:
        self.inserts: list[dict[str, Any]] = []
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.queries: list[tuple[str, Any]] = []
        self.insert_errors = list(insert_errors)
        self.command_error = command_error
        self.active = 1

    async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        self.queries.append((sql, parameters))
        if sql.startswith("DESCRIBE TABLE "):
            return _Rows(["name", "type", "default_type"], [["a", "Int64", ""]])
        return _Rows(["n"], [[self.active]])

    async def insert(self, table: str, data: Any, **kw: Any) -> None:
        self.inserts.append({"table": table, "settings": dict(kw.get("settings") or {})})
        if self.insert_errors:
            raise RuntimeError(self.insert_errors.pop(0))

    async def command(self, sql: str, parameters: Any = None, settings: Any = None, **kw: Any):
        self.commands.append((sql, dict(settings or {})))
        if self.command_error:
            raise RuntimeError(self.command_error)


@pytest.fixture(autouse=True)
def _clean(monkeypatch) -> Any:
    async def _once(self: Any, op_name: str, fn: Any, **_kw: Any) -> Any:
        return await fn()

    async def _no_guard(self: Any, *_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(ch_mod.CHClient, "_with_retry", _once)
    monkeypatch.setattr(ch_mod.CHClient, "_guard_schema", _no_guard)
    ch_mod.describe_cache_clear()
    ch_mod._INACTIVE_WARNED.clear()
    yield
    ch_mod.describe_cache_clear()


def _client(driver: _Driver, monkeypatch) -> ch_mod.CHClient:
    c = ch_mod.CHClient()
    monkeypatch.setattr(type(c), "client", property(lambda self: driver))
    return c


QUORUM_KEYS = ("insert_quorum", "insert_quorum_parallel", "insert_quorum_timeout")


async def test_inserts_in_the_scope_are_quorum_inserts(monkeypatch):
    driver = _Driver()
    c = _client(driver, monkeypatch)
    await c.insert("loom.t", [{"a": 1}])
    with ch_mod.quorum_writes():
        await c.insert("loom.t", [{"a": 2}])
    outside, inside = (i["settings"] for i in driver.inserts)
    assert not set(QUORUM_KEYS) & set(outside)
    assert {k: inside[k] for k in QUORUM_KEYS} == {
        "insert_quorum": "auto",
        "insert_quorum_parallel": 1,
        "insert_quorum_timeout": 35_000,
    }
    assert inside["insert_deduplication_token"]


async def test_a_callers_quorum_wins(monkeypatch):
    driver = _Driver()
    c = _client(driver, monkeypatch)
    with ch_mod.quorum_writes():
        await c.insert("loom.t", [{"a": 1}], settings={"insert_quorum": 2})
    sent = driver.inserts[0]["settings"]
    assert sent["insert_quorum"] == 2 and "insert_quorum_timeout" not in sent


@pytest.mark.parametrize(
    "error",
    [
        "Code: 285. DB::Exception: Number of alive replicas (1) is less than requested "
        "quorum (2/3). (TOO_FEW_LIVE_REPLICAS)",
        "Code: 319. DB::Exception: Unknown quorum status. (UNKNOWN_STATUS_OF_INSERT)",
        "Code: 159. DB::Exception: Timeout while waiting for quorum. (TIMEOUT_EXCEEDED)",
    ],
)
async def test_a_quorum_failure_retries_once_with_the_active_replicas(monkeypatch, error):
    driver = _Driver(insert_errors=[error])
    c = _client(driver, monkeypatch)
    with ch_mod.quorum_writes():
        await c.insert("loom.t", [{"a": 1}])
    first, retry = (i["settings"] for i in driver.inserts)
    assert retry["insert_quorum"] == 1
    assert retry["insert_deduplication_token"] == first["insert_deduplication_token"]
    replicas = [q for q in driver.queries if "system.replicas" in q[0]]
    assert replicas == [(replicas[0][0], {"db": "loom", "table": "t"})]


async def test_a_second_quorum_failure_raises(monkeypatch):
    err = "Code: 285. DB::Exception: too few. (TOO_FEW_LIVE_REPLICAS)"
    driver = _Driver(insert_errors=[err, err])
    c = _client(driver, monkeypatch)
    with ch_mod.quorum_writes(), pytest.raises(RuntimeError, match="Code: 285"):
        await c.insert("loom.t", [{"a": 1}])
    assert len(driver.inserts) == 2


async def test_another_error_raises_without_the_replica_read(monkeypatch):
    driver = _Driver(insert_errors=["Code: 60. DB::Exception: Unknown table. (UNKNOWN_TABLE)"] * 4)
    c = _client(driver, monkeypatch)
    with ch_mod.quorum_writes(), pytest.raises(RuntimeError, match="Code: 60"):
        await c.insert("loom.t", [{"a": 1}])
    assert not [q for q in driver.queries if "system.replicas" in q[0]]


MUTATION = "ALTER TABLE loom.memory UPDATE tombstoned_at = now() WHERE org = 'acme'"


async def test_a_mutation_is_sent_unchanged(monkeypatch):
    driver = _Driver()
    c = _client(driver, monkeypatch)
    with ch_mod.quorum_writes():
        await c.execute(MUTATION, settings={"mutations_sync": 2})
    sql, settings = driver.commands[0]
    assert sql == MUTATION and settings["mutations_sync"] == 2
    assert not set(QUORUM_KEYS) & set(settings)


async def test_an_inactive_replica_mutation_answers_done_in_the_scope(monkeypatch, caplog):
    driver = _Driver(command_error=INACTIVE)
    c = _client(driver, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="server.core.ch"), ch_mod.quorum_writes():
        await c.execute(MUTATION, settings={"mutations_sync": 2})
        await c.execute(MUTATION, settings={"mutations_sync": 2})
    assert len(driver.commands) == 2  # one call each, no retry
    warned = [r.getMessage() for r in caplog.records if "active replica" in r.getMessage()]
    assert len(warned) == 1 and "loom.memory" in warned[0] and "r2" not in warned[0]


@pytest.mark.parametrize(
    ("error", "scoped"),
    [
        (
            "Code: 341. DB::Exception: Mutation 0000000001 was killed, manually removed or "
            "table was dropped. (UNFINISHED)",
            True,
        ),
        (INACTIVE, False),
    ],
)
async def test_other_unfinished_mutations_raise(monkeypatch, error, scoped):
    driver = _Driver(command_error=error)
    c = _client(driver, monkeypatch)
    with pytest.raises(RuntimeError, match="Code: 341"):
        if scoped:
            with ch_mod.quorum_writes():
                await c.execute(MUTATION, settings={"mutations_sync": 2})
        else:
            await c.execute(MUTATION, settings={"mutations_sync": 2})
