"""Restore keeps its deadline across driver transaction cleanup and validates replies."""

from __future__ import annotations

import argparse
import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from asyncpg.transaction import Transaction

from server.cli import cell_restore
from server.cli import cell_restore_pg as local
from server.cli import cell_restore_stores as stores
from server.core import cell
from server.router import restore as protocol
from server.settings import settings
from tests.unit.test_cell_restore_protocol import descriptor

NOT_RESTORED = (
    "the cell is not restored and must not start; fix the cause and run the same command again"
)
PARTLY_RESTORED = (
    "metadata may be partly restored; "
    "fix the cause and run the same command again before starting the cell"
)
UNKNOWN = "the outcome is unknown; run the same command again before starting the cell"


def said(err: str, cause: str, outcome: str) -> None:
    """Restore prints the cause exactly as raised, then its own outcome line."""
    assert err.splitlines() == [f"loom cell restore: {cause}", f"loom cell restore: {outcome}"]


class DriverConnection:
    _pool_release_ctr = 0
    _top_xact = None
    _protocol = SimpleNamespace(is_in_transaction=lambda: False)

    def __init__(self):
        self.closed = False
        self.terminated = asyncio.Event()
        self.rollback_started = asyncio.Event()
        self.statement_started = asyncio.Event()

    def is_closed(self):
        return self.terminated.is_set()

    def transaction(self):
        return Transaction(self, None, False, False)

    async def close(self, **kwargs):
        assert kwargs["timeout"] > 0
        self.closed = True
        self.terminated.set()

    def terminate(self):
        self.terminated.set()

    async def execute(self, sql):
        if sql == "ROLLBACK;":
            self.rollback_started.set()
        if sql == "BEGIN;":
            return "BEGIN"
        self.statement_started.set()
        await self.terminated.wait()
        raise ConnectionError("connection terminated")


async def test_installed_asyncpg_rollback_is_closed_before_supervisor_cancels():
    conn = DriverConnection()
    budget = cell_restore.Budget(2)
    budget.conn = conn

    async def work():
        async with asyncio.timeout(0.01), conn.transaction():
            await conn.execute("SELECT stalled")

    with pytest.raises(TimeoutError):
        await budget.call(work())
    assert conn.rollback_started.is_set() and conn.is_closed() and conn.closed


async def test_cancelled_supervisor_closes_owned_connection_before_reaping():
    conn = DriverConnection()
    budget = cell_restore.Budget(10)
    budget.conn = conn

    async def work():
        async with conn.transaction():
            await conn.execute("SELECT stalled")

    task = asyncio.create_task(budget.call(work()))
    try:
        try:
            await asyncio.wait_for(conn.statement_started.wait(), 10)
        except TimeoutError:
            if task.done():
                await task
            raise
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert conn.is_closed() and conn.closed
    finally:
        task.cancel()
        conn.terminate()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "local_mode,directory_mode,first,expected",
    [
        (None, "recording", True, "recording"),
        ("enforced", "recording", True, "enforced"),
        ("recording", "enforced", True, "enforced"),
        (None, "enforced", False, "enforced"),
    ],
)
def test_mode_only_rises(local_mode, directory_mode, first, expected):
    assert (
        local.target_mode(local_mode, {**descriptor(), "mode": directory_mode, "is_first": first})
        == expected
    )


@pytest.mark.parametrize("wait", [0, -1, float("inf"), float("nan")])
def test_invalid_deadline_refuses_before_connect(monkeypatch, wait):
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_dsn", "postgres://not-connected")
    assert cell_restore._args_problem(argparse.Namespace(cell="first", wait=wait))


async def _http(monkeypatch, status, answer):
    async def respond(request):
        assert request.headers["authorization"] == f"Bearer {settings.router_operator_token}"
        return httpx.Response(status, json=answer)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
    )


async def test_changed_count_restarts(monkeypatch):
    old = descriptor()
    new = {**old, "placed": 4}
    await _http(monkeypatch, 409, {"descriptor": new, "sha256": protocol.digest(new)})
    with pytest.raises(protocol.SnapshotChanged):
        await cell_restore._page(
            httpx.URL("https://router.test"), "first", "dep-first", "b", old, 1
        )


async def test_configuration_changed_reply_cannot_restart(monkeypatch):
    old = descriptor()
    new = {
        **old,
        "bucket": "different",
        "current_fp": cell.as_value({"deployment_id": "dep-first", "bucket": "different"}),
    }
    await _http(monkeypatch, 409, {"descriptor": new, "sha256": protocol.digest(new)})
    # A definite refusal, so after the claim it reports partly restored, not unknown.
    with pytest.raises(cell_restore.NotRestored, match="configuration or identity changed"):
        await cell_restore._page(
            httpx.URL("https://router.test"), "first", "dep-first", "b", old, 1
        )


async def test_oversize_http_response_refuses_before_decoding(monkeypatch):
    await _http(monkeypatch, 200, {"padding": "x" * protocol.MAX_RESPONSE_BYTES})
    with pytest.raises(ValueError, match="byte bound"):
        await cell_restore._page(
            httpx.URL("https://router.test"), "first", "dep-first", None, None, 1
        )


@pytest.mark.parametrize(
    ("status", "answer", "said"),
    [
        (409, {"error": "the restored stores name another deployment"}, "(409): the restored"),
        (401, {"error": "operator credential refused"}, "(401): operator credential refused"),
        (404, {"error": "no cell", "code": "NO_SUCH_CELL"}, "(404 NO_SUCH_CELL): no cell"),
        (
            503,
            {"error": "deadline", "code": "BACKEND_UNAVAILABLE"},
            "the directory is unavailable for restore-read (503 BACKEND_UNAVAILABLE): deadline",
        ),
    ],
)
async def test_a_router_answer_names_its_status_error_and_code(monkeypatch, status, answer, said):
    await _http(monkeypatch, status, answer)
    with pytest.raises(cell_restore.NotRestored, match=re.escape(said)):
        await cell_restore._page(
            httpx.URL("https://router.test"), "first", "dep-first", None, None, 1
        )


async def test_gateway_answer_is_not_a_router_refusal(monkeypatch):
    await _http(monkeypatch, 503, {"error": "upstream unavailable"})
    with pytest.raises(ValueError, match="did not answer") as error:
        await cell_restore._page(
            httpx.URL("https://router.test"), "first", "dep-first", None, None, 1
        )
    assert not isinstance(error.value, cell_restore.NotRestored)


async def test_router_without_the_route_is_named_not_upgraded(monkeypatch):
    await _http(monkeypatch, 404, {"error": "the router answers no such path"})
    with pytest.raises(cell_restore.NotRestored, match="a router replica is not upgraded"):
        await cell_restore._page(
            httpx.URL("https://router.test"), "first", "dep-first", None, None, 1
        )


async def test_non_json_gateway_page_is_not_a_router_answer(monkeypatch):
    async def respond(request):
        return httpx.Response(502, text="<html>bad gateway</html>")

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
    )
    with pytest.raises(ValueError, match=re.escape("did not answer restore-read (502)")) as error:
        await cell_restore._page(
            httpx.URL("https://router.test"), "first", "dep-first", None, None, 1
        )
    assert not isinstance(error.value, cell_restore.NotRestored)


def test_router_refusal_is_reported_as_definite(monkeypatch, capsys):
    from server.core import ch

    monkeypatch.setattr(cell_restore, "_args_problem", lambda args: "")
    monkeypatch.setattr(
        cell_restore.cell_cli, "operator_router", lambda args: httpx.URL("https://router.test")
    )
    monkeypatch.setattr(cell_restore, "connect_verified", AsyncMock())
    monkeypatch.setattr(cell_restore, "disconnect", AsyncMock())
    monkeypatch.setattr(ch, "get_client", lambda: object())
    refused = cell_restore.NotRestored("the router refused restore-read (401): refused")
    monkeypatch.setattr(cell_restore.Restore, "run", AsyncMock(side_effect=refused))
    assert cell_restore.cmd_restore(argparse.Namespace(cell="first", wait=10)) == 1
    err = capsys.readouterr().err
    said(err, "the router refused restore-read (401): refused", NOT_RESTORED)


def _restore_through_control(
    monkeypatch, operator, *, schema=None, migrate=None, connect=None, pages=None
):
    """Run the real restore up to its control claim against `operator`'s answers."""
    from uuid import uuid4

    from server.cli import cell_attach_pg as apg
    from server.cli import cell_control
    from server.core import ch
    from server.router import directory

    row = {name: descriptor().get(name) for name in directory.CONTROL_FIELDS}
    row["mutation_generation"] = str(uuid4())
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: operator(request, row))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**{**kw, "transport": transport}))
    monkeypatch.setattr(cell_restore, "_args_problem", lambda args: "")
    monkeypatch.setattr(
        cell_restore.cell_cli, "operator_router", lambda args: httpx.URL("https://router.test")
    )
    monkeypatch.setattr(cell_restore, "connect_verified", AsyncMock(side_effect=connect))
    monkeypatch.setattr(cell_restore, "disconnect", AsyncMock())
    monkeypatch.setattr(ch, "get_client", lambda: object())
    for name in ("open", "check_stores"):
        monkeypatch.setattr(cell_restore.Restore, name, AsyncMock())
    page = (
        AsyncMock(side_effect=pages)
        if pages
        else AsyncMock(return_value={"descriptor": descriptor()})
    )
    monkeypatch.setattr(cell_restore.Restore, "page", page)
    monkeypatch.setattr(apg, "direct_refusals", AsyncMock(return_value=[]))
    monkeypatch.setattr(apg, "encoding_refusals", AsyncMock(return_value=[]))
    monkeypatch.setattr(apg, "take_lock", AsyncMock())
    monkeypatch.setattr(stores, "identity", AsyncMock(return_value={"deployment_id": "dep-first"}))
    monkeypatch.setattr(stores, "stopped_and_schema", AsyncMock(side_effect=schema))
    monkeypatch.setattr(stores, "check_descriptor", lambda value, recorded: None)
    monkeypatch.setattr(local, "checked", AsyncMock())
    monkeypatch.setattr(cell_control, "check_lock", AsyncMock())
    monkeypatch.setattr(cell_control, "paired", AsyncMock())
    monkeypatch.setattr(cell_restore, "_migrate", AsyncMock(side_effect=migrate))
    return cell_restore.cmd_restore(argparse.Namespace(cell="first", wait=10))


def _refuse(status, code, *, claim):
    def operator(request, row):
        if claim and request.method == "GET":
            return httpx.Response(200, json=row)
        return httpx.Response(status, json={"error": "operator refused", "code": code})

    return operator


@pytest.mark.parametrize(
    ("operator", "cause"),
    [
        (_refuse(401, "UNAUTHORIZED", claim=False), "the read (401 UNAUTHORIZED)"),
        (_refuse(409, "CONTROL_CHANGED", claim=True), "/claim (409 CONTROL_CHANGED)"),
    ],
)
def test_operator_refusal_is_reported_as_definite(monkeypatch, capsys, operator, cause):
    assert _restore_through_control(monkeypatch, operator) == 1
    err = capsys.readouterr().err
    said(err, f"cell control: router refused {cause}: operator refused", NOT_RESTORED)


def test_unavailable_directory_before_the_claim_is_reported_as_definite(monkeypatch, capsys):
    operator = _refuse(503, "BACKEND_UNAVAILABLE", claim=False)
    assert _restore_through_control(monkeypatch, operator) == 1
    err = capsys.readouterr().err
    said(
        err,
        "cell control: the directory is unavailable (the read, 503): stop and rerun",
        NOT_RESTORED,
    )


def test_local_refusal_before_the_claim_is_reported_as_definite(monkeypatch, capsys):
    def operator(request, row):
        raise AssertionError("the router was asked before the local refusal")

    recent = ValueError("a worker reports a recent pass; stop every worker before restore")
    assert _restore_through_control(monkeypatch, operator, schema=recent) == 1
    err = capsys.readouterr().err
    said(err, "a worker reports a recent pass; stop every worker before restore", NOT_RESTORED)


def test_failure_after_the_claim_keeps_the_unknown_outcome(monkeypatch, capsys):
    def operator(request, row):
        return httpx.Response(200, json=row)

    failed = RuntimeError("migration failed")
    assert _restore_through_control(monkeypatch, operator, migrate=failed) == 1
    err = capsys.readouterr().err
    said(err, "migration failed", UNKNOWN)


def test_router_refusal_after_the_claim_names_the_rerun(monkeypatch, capsys):
    calls = []

    def operator(request, row):
        calls.append(request.method)
        if len(calls) > 2:  # the control read after the GET and the claim
            return httpx.Response(409, json={"error": "operator refused", "code": "CHANGED"})
        return httpx.Response(200, json=row)

    async def finish(self, first):
        await self.budget.call(self.control(first["descriptor"]))

    monkeypatch.setattr(stores, "nonces", AsyncMock())
    monkeypatch.setattr(cell_restore.Restore, "finish", finish)
    assert _restore_through_control(monkeypatch, operator) == 1
    err = capsys.readouterr().err
    assert calls == ["GET", "POST", "GET"]
    said(
        err,
        "cell control: router refused the read (409 CHANGED): operator refused",
        PARTLY_RESTORED,
    )


@pytest.mark.parametrize(
    "restarted", [{**descriptor(), "bucket": "different"}, {**descriptor(), "placed": 2}]
)
def test_a_configuration_change_on_restart_reports_partly_restored(monkeypatch, capsys, restarted):
    from server.cli import cell_restore_triggers

    def operator(request, row):
        return httpx.Response(200, json=row)

    rows = {"mode": "enforced", "own": None}
    monkeypatch.setattr(stores, "nonces", AsyncMock())
    monkeypatch.setattr(cell_restore.Restore, "copy", AsyncMock())
    monkeypatch.setattr(cell_restore.Restore, "compare", AsyncMock(return_value=0))
    monkeypatch.setattr(local, "state", AsyncMock(return_value=rows))
    monkeypatch.setattr(cell_restore_triggers, "repair", AsyncMock())
    pages = [
        {"descriptor": descriptor()},
        protocol.SnapshotChanged("directory placements changed during restore"),
        {"descriptor": restarted},
    ]
    assert _restore_through_control(monkeypatch, operator, pages=pages) == 1
    err = capsys.readouterr().err
    said(err, "directory configuration or identity changed during restore", PARTLY_RESTORED)


def test_a_registration_change_after_the_claim_reports_partly_restored(monkeypatch, capsys):
    calls = []

    def operator(request, row):
        calls.append(request.method)
        if len(calls) > 2:  # the control read after the GET and the claim
            row = {**row, "current_fp": cell.as_value({"deployment_id": "dep-other"})}
        return httpx.Response(200, json=row)

    async def finish(self, first):
        await self.budget.call(self.control(first["descriptor"]))

    monkeypatch.setattr(stores, "nonces", AsyncMock())
    monkeypatch.setattr(cell_restore.Restore, "finish", finish)
    assert _restore_through_control(monkeypatch, operator) == 1
    err = capsys.readouterr().err
    assert calls == ["GET", "POST", "GET"]
    said(err, "restore registration or fingerprints changed", PARTLY_RESTORED)


def test_a_generation_change_after_the_claim_reports_partly_restored(monkeypatch, capsys):
    from uuid import uuid4

    calls = []

    def operator(request, row):
        calls.append(request.method)
        if len(calls) > 2:  # a delayed earlier claim moved the generation
            row = {**row, "mutation_generation": str(uuid4())}
        return httpx.Response(200, json=row)

    async def finish(self, first):
        await self.budget.call(self.control(first["descriptor"]))

    monkeypatch.setattr(stores, "nonces", AsyncMock())
    monkeypatch.setattr(cell_restore.Restore, "finish", finish)
    assert _restore_through_control(monkeypatch, operator) == 1
    err = capsys.readouterr().err
    said(err, "restore control generation or registration changed", PARTLY_RESTORED)


def test_unavailable_directory_after_the_claim_keeps_the_unknown_outcome(monkeypatch, capsys):
    operator = _refuse(503, "BACKEND_UNAVAILABLE", claim=True)
    assert _restore_through_control(monkeypatch, operator) == 1
    err = capsys.readouterr().err
    said(
        err,
        "cell control: the directory is unavailable (/claim, 503); "
        "the change may have committed: stop and rerun",
        UNKNOWN,
    )


def test_clickhouse_connect_failure_is_reported_as_definite(monkeypatch, capsys):
    def operator(request, row):
        raise AssertionError("the router was asked after a failed connect")

    refused = OSError("connection refused")
    assert _restore_through_control(monkeypatch, operator, connect=refused) == 1
    err = capsys.readouterr().err
    said(err, "connection refused", NOT_RESTORED)


def test_directory_fingerprint_uses_full_configured_org_reader(monkeypatch):
    from server.code.domain.index import repos

    monkeypatch.setattr(cell, "_operator_orgs", None)
    monkeypatch.setattr(repos, "operator_orgs", lambda: {"repo-only"})
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "document_s3_bucket", "")
    value = descriptor()
    value["current_fp"] = cell.as_value(
        {**cell.fingerprint("dep-first"), "configured_orgs": ["repo-only"]}
    )
    stores.check_descriptor(value, {"deployment_id": "dep-first"})
    assert "repo-only" in cell.fingerprint("dep-first")["configured_orgs"]


@pytest.mark.parametrize("disconnect_failure", [False, True])
def test_cli_cancellation_names_retry_and_preserves_cancellation(
    monkeypatch, capsys, disconnect_failure
):
    from server.core import ch

    cancelled = asyncio.CancelledError("lost commit response")
    monkeypatch.setattr(cell_restore, "_args_problem", lambda args: "")
    monkeypatch.setattr(
        cell_restore.cell_cli, "operator_router", lambda args: httpx.URL("https://router.test")
    )
    monkeypatch.setattr(cell_restore, "connect_verified", AsyncMock())
    monkeypatch.setattr(
        cell_restore,
        "disconnect",
        AsyncMock(side_effect=RuntimeError("disconnect failed") if disconnect_failure else None),
    )
    monkeypatch.setattr(ch, "get_client", lambda: object())
    monkeypatch.setattr(cell_restore.Restore, "run", AsyncMock(side_effect=cancelled))
    with pytest.raises(asyncio.CancelledError) as error:
        cell_restore.cmd_restore(argparse.Namespace(cell="first", wait=10))
    assert error.value is cancelled
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.splitlines() == [f"loom cell restore: {UNKNOWN}"]


async def test_second_cancellation_during_public_close_preserves_first_cancellation():
    started, release, cancelled_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
    conn = DriverConnection()

    async def stalled_close(**kwargs):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled_close.set()
            raise
        conn.closed = True
        conn.terminated.set()

    conn.close = stalled_close
    budget = cell_restore.Budget(10)
    budget.conn = conn
    task = asyncio.create_task(budget.call(conn.execute("SELECT stalled")))
    try:
        try:
            await asyncio.wait_for(conn.statement_started.wait(), 10)
        except TimeoutError:
            if task.done():
                await task
            raise
        task.cancel("first cancellation")
        await asyncio.wait_for(started.wait(), 10)
        task.cancel("second cancellation")
        await asyncio.sleep(0)
        assert not cancelled_close.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError, match="first cancellation"):
            await asyncio.wait_for(task, 10)
        assert conn.is_closed() and conn.closed and not cancelled_close.is_set()
    finally:
        release.set()
        task.cancel()
        conn.terminate()
        await asyncio.gather(task, return_exceptions=True)


async def test_budget_keeps_original_failure_when_owned_close_fails():
    conn = DriverConnection()
    budget = cell_restore.Budget(10)
    budget.conn = conn

    async def broken_close(**kwargs):
        raise RuntimeError("cleanup failure")

    async def failing_work():
        raise ValueError("operation failure")

    conn.close = broken_close
    with pytest.raises(ValueError, match="operation failure"):
        await budget.call(failing_work())
    assert conn.is_closed()


def test_retained_configuration_mismatch_names_recovery_without_changing_prepare(
    monkeypatch, capsys
):
    import json

    from server.core import ch

    monkeypatch.setattr(cell_restore, "_args_problem", lambda args: "")
    monkeypatch.setattr(
        cell_restore.cell_cli, "operator_router", lambda args: httpx.URL("https://router.test")
    )
    monkeypatch.setattr(cell_restore, "connect_verified", AsyncMock())
    monkeypatch.setattr(cell_restore, "disconnect", AsyncMock())
    monkeypatch.setattr(ch, "get_client", lambda: object())
    monkeypatch.setattr(
        cell_restore.Restore,
        "run",
        AsyncMock(
            return_value={"prepare_required": False, "configuration_recovery_required": True}
        ),
    )
    assert cell_restore.cmd_restore(argparse.Namespace(cell="first", wait=10)) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out)["prepare_required"] is False
    assert "restore a matching configuration" in printed.err
    assert "before starting processes" in printed.err


async def test_closed_restore_attempt_refuses_before_raw_acquisition(monkeypatch):
    from server.core import pg

    connect = AsyncMock(return_value=DriverConnection())
    monkeypatch.setattr(pg, "connect_dedicated", connect)
    budget = cell_restore.Budget(10)
    budget.closed = True
    runner = cell_restore.Restore(
        argparse.Namespace(cell="first"), httpx.URL("http://127.0.0.1:7901"), budget
    )
    with pytest.raises(cell_restore.NotRestored, match="cannot open another session"):
        await runner.run(object())
    connect.assert_not_awaited()


@pytest.mark.parametrize("encoding", ["LATIN1", "SQL_ASCII", "UTF8"])
async def test_restore_refuses_unsupported_encoding_before_control_writes(monkeypatch, encoding):
    import asyncpg

    from server.cli import cell_attach_pg as apg
    from server.cli import cell_restore_stores
    from server.core import pg

    monkeypatch.setattr(settings, "pg_dsn", "postgres://not-connected")
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(cell, "read_state_if_present", AsyncMock(return_value=("open", "")))
    monkeypatch.setattr(pg, "_expected", None)
    conn = DriverConnection()
    conn.fetchval = AsyncMock(return_value=encoding)
    monkeypatch.setattr(asyncpg, "connect", AsyncMock(return_value=conn))
    monkeypatch.setattr(pg, "_check_deployment", AsyncMock())
    monkeypatch.setattr(pg, "init_connection", AsyncMock())
    monkeypatch.setattr(apg, "direct_refusals", AsyncMock(return_value=[]))
    lock = AsyncMock(side_effect=ValueError("healthy encoding reached the lock boundary"))
    monkeypatch.setattr(apg, "take_lock", lock)
    later = []
    for module, name in (
        (cell_restore_stores, "identity"),
        (cell_restore_stores, "stopped_and_schema"),
        (cell_restore_stores, "nonces"),
        (cell_restore, "_migrate"),
    ):
        callback = AsyncMock()
        monkeypatch.setattr(module, name, callback)
        later.append(callback)
    runner = cell_restore.Restore(
        argparse.Namespace(cell="first"), httpx.URL("http://127.0.0.1:7901"), cell_restore.Budget(5)
    )
    for name in ("control", "finish"):
        callback = AsyncMock()
        monkeypatch.setattr(runner, name, callback)
        later.append(callback)
    expected = "healthy encoding reached the lock boundary" if encoding == "UTF8" else "not UTF8"
    with pytest.raises(ValueError, match=expected):
        await runner.run(object())
    if encoding == "UTF8":
        lock.assert_awaited_once_with(conn, "restore")
    else:
        lock.assert_not_awaited()
        conn.fetchval.assert_awaited_once_with(
            "SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = current_database()"
        )
    for callback in later:
        callback.assert_not_awaited()
    assert runner.budget.conn is conn
    assert conn.is_closed() and conn.closed


async def test_budget_admits_work_through_the_retirement_gate(monkeypatch):
    import os

    from server.core import retirement

    gate = retirement.RetirementGate()
    gate.closed = True
    monkeypatch.setattr(retirement, "_gate", gate)
    monkeypatch.setattr(retirement, "_pid", os.getpid())
    started = []

    async def work():
        started.append(True)

    budget = cell_restore.Budget(10)
    with pytest.raises(retirement.ProcessStopping):
        await budget.call(work())
    assert started == [] and budget.closed
    await budget.call(work(), cleanup=True)
    assert started == [True]


@pytest.mark.asyncio
async def test_migrations_run_bounded_by_the_rest_of_the_wait(monkeypatch):
    from server.core.schema import pg_migrate

    calls = []

    class Connection:
        async def execute(self, sql):
            calls.append(sql)

    async def migrate(conn):
        calls.append("migrate")

    async def transaction(conn, work):
        calls.append(work)

    monkeypatch.setattr(pg_migrate, "migrate_borrowed", migrate)
    monkeypatch.setattr(cell_restore.local, "schema_current", AsyncMock(return_value=True))
    monkeypatch.setattr(cell_restore.local, "transaction", transaction)
    await cell_restore._migrate(Connection(), 12.5)
    assert calls == [
        "SET statement_timeout = 12500",
        "SET client_connection_check_interval = '1s'",
        "migrate",
        "RESET statement_timeout",
        "RESET client_connection_check_interval",
        # A file a cancelled run left applied but unacknowledged is flushed here.
        cell_restore.local.nothing,
    ]


@pytest.mark.parametrize(
    ("state", "first", "sole", "resume"),
    [
        ("attaching", True, True, True),
        ("attaching", True, False, False),
        ("attaching", False, False, False),
        ("serving", True, True, False),
    ],
)
def test_resume_attach_is_reported_for_an_attaching_sole_first_cell_only(
    state, first, sole, resume
):
    value = {**descriptor(), "state": state, "is_first": first, "sole_cell": sole}
    assert local.resume_attach(value) is resume


@pytest.mark.asyncio
async def test_a_failing_migration_closes_the_session_it_ran_on(monkeypatch):
    from server.core.schema import pg_migrate

    class Connection:
        async def execute(self, sql):
            pass

    class Owner:
        conn = None
        closed = None

        async def close(self, *, end):
            self.closed = self.conn

    async def migrate(conn):
        raise RuntimeError("migration failed")

    monkeypatch.setattr(pg_migrate, "migrate_borrowed", migrate)
    budget, conn, owner = cell_restore.Budget(5), Connection(), Owner()
    budget.conn, budget._owner = conn, owner
    with pytest.raises(RuntimeError, match="migration failed"):
        await budget.call(cell_restore._migrate(conn, budget.left()))
    assert budget.closed and owner.closed is conn


@pytest.mark.asyncio
async def test_a_wait_past_postgres_timeout_range_sets_its_largest_value(monkeypatch):
    from server.core.schema import pg_migrate

    calls = []

    class Connection:
        async def execute(self, sql):
            calls.append(sql)

    monkeypatch.setattr(pg_migrate, "migrate_borrowed", AsyncMock())
    monkeypatch.setattr(cell_restore.local, "schema_current", AsyncMock(return_value=True))
    monkeypatch.setattr(cell_restore.local, "transaction", AsyncMock())
    await cell_restore._migrate(Connection(), 3_000_000.0)
    assert calls[0] == f"SET statement_timeout = {2**31 - 1}"


def test_a_directory_outage_on_restore_read_is_not_called_a_refusal():
    answer = {"error": "the directory could not be read: OSError", "code": "BACKEND_UNAVAILABLE"}
    error = cell_restore._refusal(503, answer)
    assert isinstance(error, cell_restore.NotRestored)
    assert str(error).startswith("the directory is unavailable for restore-read (503")
    assert "refused" not in str(error)


def test_a_lost_router_reply_after_the_claim_names_one_next_step(monkeypatch, capsys):
    calls = []

    def operator(request, row):
        calls.append(request.method)
        if len(calls) > 2:  # the control read after the GET and the claim
            raise httpx.ConnectError("gone")
        return httpx.Response(200, json=row)

    async def finish(self, first):
        await self.budget.call(self.control(first["descriptor"]))

    monkeypatch.setattr(stores, "nonces", AsyncMock())
    monkeypatch.setattr(cell_restore.Restore, "finish", finish)
    assert _restore_through_control(monkeypatch, operator) == 1
    err = capsys.readouterr().err
    said(err, "cell control: router reply unknown (ConnectError): stop and rerun", UNKNOWN)


def test_a_cause_carrying_its_own_advice_is_printed_whole(monkeypatch, capsys):
    from server.cli import cell_control

    def operator(request, row):
        return httpx.Response(200, json=row)

    lost = cell_control.refused("operator lock lost: stop and rerun with a fresh claim")
    assert _restore_through_control(monkeypatch, operator, migrate=lost) == 1
    said(
        capsys.readouterr().err,
        "cell control: operator lock lost: stop and rerun with a fresh claim",
        UNKNOWN,
    )


@pytest.mark.asyncio
async def test_a_migration_drift_is_a_refusal_a_rerun_meets_again(monkeypatch):
    from server.core.schema import pg_migrate

    class Connection:
        async def execute(self, sql):
            pass

    async def drifted(conn):
        raise pg_migrate.MigrationDrift("ledger names 099_gone.sql, which this build lacks")

    monkeypatch.setattr(pg_migrate, "migrate_borrowed", drifted)
    with pytest.raises(cell_restore.NotRestored, match="099_gone.sql"):
        await cell_restore._migrate(Connection(), 10.0)
