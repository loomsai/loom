"""A request's writes start before its admission time plus `write_deadline.DEADLINE_S`; a
later ClickHouse insert attempt, Postgres insert or commit, or post-handler row answers 504
REQUEST_DEADLINE, while its handler, its reads and streams, its deletes and its ledger rows
run on, and an erasure it runs stops before the deadline for the recovery worker to resume
(server/core/write_deadline.py)."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

import server.core.ch as ch_mod
from server.auth import tenancy
from server.core import background, idempotency, pg, request_tail, write_deadline
from server.core.control_state import KeeperControlState
from server.core.diagnostics import private_work
from server.core.errors import RequestDeadlineError
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import handlers, saga
from server.observability import events
from server.transport import gates, post_rows
from server.transport._common import begin_request
from tests.unit.clock_fake import ManualClock
from tests.unit.erasure_saga_stub import saga_runner

ROOT = Path(__file__).resolve().parents[2]

R = 600.0


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The deadline's monotonic clock, moved by the test."""
    manual = ManualClock(t=1000.0)
    monkeypatch.setattr(write_deadline, "time", SimpleNamespace(monotonic=manual.monotonic))
    monkeypatch.setattr(write_deadline, "DEADLINE_S", R)
    return manual


def _past(clock: ManualClock) -> None:
    write_deadline.start()
    clock.advance(R)


class _Driver:
    """The driver behind CHClient: what reaches it."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        # Run before an attempt answers: what happens while it is in flight.
        self.during: Any = None

    async def query(self, sql: str, parameters: Any, settings: Any, **kwargs: Any) -> Any:
        self.sent.append(sql)
        return SimpleNamespace(column_names=["v"], result_rows=[(1,)], summary={})

    async def command(self, sql: str, **kwargs: Any) -> Any:
        self.sent.append(sql)
        if self.during is not None:
            self.during()
        return SimpleNamespace(summary={})

    async def insert(self, *args: Any, **kwargs: Any) -> Any:
        self.sent.append("insert")
        if self.during is not None:
            self.during()

    async def raw_stream(self, sql: str, **kwargs: Any) -> Any:
        self.sent.append(sql)
        return _Stream()


class _Stream:
    async def __aenter__(self) -> _Stream:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    def __aiter__(self) -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"a"
            yield b"b"

        return chunks()


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch) -> tuple[ch_mod.CHClient, _Driver]:
    fake = _Driver()

    async def unguarded(*args: Any, **kwargs: Any) -> None:
        return None

    client = ch_mod.CHClient()
    monkeypatch.setattr(type(client), "client", property(lambda self: fake))
    monkeypatch.setattr(ch_mod, "guard_pending_schema", unguarded)
    return client, fake


async def test_a_clickhouse_insert_past_the_deadline_never_reaches_the_server(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    client, fake = driver
    _past(clock)
    with pytest.raises(RequestDeadlineError) as refused:
        await client.insert("loom.agent_turn_usage", [{"org": "o", "namespace": "n"}])
    assert refused.value.code == "REQUEST_DEADLINE" and refused.value.status_code == 504
    with pytest.raises(RequestDeadlineError):
        await client.execute("INSERT INTO loom.memory SELECT * FROM loom.memory")
    assert "insert" not in fake.sent and not any(sql.startswith("INSERT") for sql in fake.sent)


async def test_reads_updates_deletes_and_streams_run_past_the_deadline(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    """None of them adds a row an erasure would miss."""
    client, fake = driver
    _past(clock)
    assert await client.query_all("SELECT 1 AS v") == [{"v": 1}]
    await client.execute("ALTER TABLE loom.memory DELETE WHERE org = 'o'")
    await client.execute("UPDATE loom.memory SET pinned = 0 WHERE org = 'o'")
    async with client.raw_stream("SELECT body FROM loom.blobs FORMAT RawBLOB") as stream:
        assert [chunk async for chunk in stream] == [b"a", b"b"]
    assert fake.sent == [
        "SELECT 1 AS v",
        "ALTER TABLE loom.memory DELETE WHERE org = 'o'",
        "UPDATE loom.memory SET pinned = 0 WHERE org = 'o'",
        "SELECT body FROM loom.blobs FORMAT RawBLOB",
    ]


@pytest.mark.parametrize("insert", [True, False])
async def test_a_retry_that_would_start_past_the_deadline_is_refused(
    clock: ManualClock,
    driver: tuple[ch_mod.CHClient, _Driver],
    monkeypatch: pytest.MonkeyPatch,
    insert: bool,
) -> None:
    """The first attempt starts in time and fails with a replica-bound error after the
    deadline; its retry, which would start past it, never reaches the server."""
    client, fake = driver

    async def reconnect(seen: int | None = None) -> None:
        return None

    def fails_late() -> None:
        clock.advance(R)
        raise DatabaseError("Code: 242. DB::Exception: Table is in readonly mode")

    monkeypatch.setattr(client, "_reconnect", reconnect)
    fake.during = fails_late
    write_deadline.start()
    with pytest.raises(RequestDeadlineError):
        if insert:
            await client.insert("loom.agent_turn_usage", [{"org": "o", "namespace": "n"}])
        else:
            await client.execute("INSERT INTO loom.memory SELECT * FROM loom.memory")
    writes = [sql for sql in fake.sent if sql == "insert" or sql.startswith("INSERT")]
    assert len(writes) == 1


@pytest.mark.parametrize("delete", [False, True])
async def test_a_control_state_retry_past_the_deadline_is_refused(
    clock: ManualClock,
    driver: tuple[ch_mod.CHClient, _Driver],
    monkeypatch: pytest.MonkeyPatch,
    delete: bool,
) -> None:
    """A compare-and-set and a delete are ALTERs, which the client sends past the deadline:
    the store checks each attempt, and a check the caller has set runs before it."""
    client, fake = driver
    asked: list[int] = []

    async def reconnect(seen: int | None = None) -> None:
        return None

    async def unchanged(sql: str, parameters: Any, settings: Any, **kwargs: Any) -> Any:
        row = ("f:k", 1, "g1", "other", "{}")
        names = ["key", "rev", "gen", "by", "body"]
        return SimpleNamespace(column_names=names, result_rows=[row], summary={})

    def fails_late() -> None:
        clock.advance(R)
        raise DatabaseError("Code: 242. DB::Exception: Table is in readonly mode")

    monkeypatch.setattr(client, "_reconnect", reconnect)
    monkeypatch.setattr(fake, "query", unchanged)
    fake.during = fails_late
    state = KeeperControlState(client)
    write_deadline.start()
    with ch_mod.checked_attempts(lambda: asked.append(1)), pytest.raises(RequestDeadlineError):
        if delete:
            await state.delete_if("f:k", 1, "g1")
        else:
            await state.cas("f:k", 1, "g1", {"n": 1})
    assert len(fake.sent) == 1, fake.sent
    assert len(asked) >= 2, "the caller's check runs before each attempt too"


async def test_a_write_just_before_the_deadline_starts(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    client, fake = driver
    write_deadline.start()
    clock.advance(R - 0.001)
    await client.execute("INSERT INTO loom.memory SELECT * FROM loom.memory")
    assert fake.sent == ["INSERT INTO loom.memory SELECT * FROM loom.memory"]


async def test_no_deadline_outside_a_request(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    """A worker pass, the boot and a CLI command draw none: their own bounds apply."""
    client, fake = driver
    clock.advance(10 * R)
    await client.execute("INSERT INTO loom.memory SELECT * FROM loom.memory")
    assert fake.sent == ["INSERT INTO loom.memory SELECT * FROM loom.memory"]


class _Conn:
    """A pooled Postgres connection: its statements, its transaction's start, commit and
    rollback."""

    def __init__(self) -> None:
        self.log: list[str] = []

    def is_closed(self) -> bool:
        return False

    def transaction(self) -> Any:
        log = self.log

        class _Tx:
            async def start(self) -> None:
                log.append("BEGIN")

            async def commit(self) -> None:
                log.append("COMMIT")

            async def rollback(self) -> None:
                log.append("ROLLBACK")

        return _Tx()

    async def execute(self, sql: str, *args: Any) -> str:
        self.log.append(sql)
        return "UPDATE 1"

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.log.append(sql)
        return [(1,)]


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch) -> _Conn:
    fake = _Conn()

    @asynccontextmanager
    async def connection() -> AsyncIterator[_Conn]:
        yield fake

    monkeypatch.setattr(pg, "connection", connection)
    return fake


async def test_a_postgres_commit_past_the_deadline_rolls_back(
    clock: ManualClock, conn: _Conn
) -> None:
    write_deadline.start()
    with pytest.raises(RequestDeadlineError):
        async with pg.transaction() as tx:
            await tx.execute("UPDATE loom.idempotency SET state = 'done'")
            clock.advance(R)
    assert conn.log == ["BEGIN", "UPDATE loom.idempotency SET state = 'done'", "ROLLBACK"]


async def test_a_postgres_statement_that_adds_rows_is_refused_past_the_deadline(
    clock: ManualClock, conn: _Conn
) -> None:
    _past(clock)
    for sql in (
        "INSERT INTO loom.tenancy (org) VALUES ($1) ON CONFLICT DO NOTHING RETURNING org",
        "WITH gone AS (DELETE FROM loom.idempotency WHERE org = $1) INSERT INTO loom.t SELECT 1",
        "MERGE INTO loom.tenancy t USING (SELECT $1 AS org) s ON t.org = s.org "
        "WHEN NOT MATCHED THEN INSERT (org) VALUES (s.org)",
    ):
        with pytest.raises(RequestDeadlineError):
            await pg.fetch(sql, "o")
        with pytest.raises(RequestDeadlineError):
            await pg.execute(sql, "o")
    assert conn.log == []
    # A read, a delete, an update and a lock add no row: they run.
    runs = (
        "SELECT updated_at, deleted FROM loom.orgs",
        "DELETE FROM loom.idempotency WHERE org = $1",
        "UPDATE loom.idempotency SET lease_until = now() WHERE org = $1",
        "SELECT pg_advisory_lock($1)",
    )
    for sql in runs:
        await pg.execute(sql, "o")
    assert conn.log == list(runs)


async def test_an_idempotency_claim_is_given_up_past_the_deadline(
    clock: ManualClock, conn: _Conn
) -> None:
    """A call answered 504 REQUEST_DEADLINE frees its key, so the retry runs at once rather
    than waiting out the claim's lease."""
    _past(clock)
    await idempotency._pg_release("o", "k", 1)
    assert len(conn.log) == 1 and conn.log[0].startswith("WITH gone AS (DELETE")


async def test_a_spawned_task_carries_the_deadline_and_a_detached_one_does_not(
    clock: ManualClock,
) -> None:
    async def write() -> str:
        write_deadline.check("a write")
        return "written"

    _past(clock)
    with pytest.raises(RequestDeadlineError):
        await background.create_deferred_task(write())
    with pytest.raises(RequestDeadlineError):
        await background.TaskSet().spawn(write(), name="child")
    # A process-lifetime task belongs to no request.
    assert await background.detached_task(write(), name="loop") == "written"


async def test_the_gate_draws_the_deadline_and_a_new_request_clears_it(
    clock: ManualClock,
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["memory.set"]
    target = gates.authz_target(op, org="o", namespace="n", auth=None)
    await gates.authorize(op, None, target, transport="http")
    clock.advance(R - 1)
    write_deadline.check("a write")
    clock.advance(1)
    with pytest.raises(RequestDeadlineError):
        write_deadline.check("a write")
    # The next call an MCP batch serves on this task starts with none.
    begin_request()
    write_deadline.check("a write")


async def test_the_deadline_is_drawn_before_the_org_check_that_admits_the_call(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measured from before the org check, however long it takes: drawn after it, the
    deadline would move later than the moment the org was last seen active."""

    async def slow_check(org: str | None, auth: Any) -> None:
        clock.advance(100)

    monkeypatch.setattr(tenancy, "ensure_held", slow_check)
    await tenancy.acted_for_and_held("o", None)
    clock.advance(R - 100)
    with pytest.raises(RequestDeadlineError):
        write_deadline.check("a write")


async def test_a_second_check_in_the_handler_keeps_the_first_deadline(
    clock: ManualClock,
) -> None:
    await tenancy.acted_for_and_held("o", None)
    clock.advance(R - 1)
    await tenancy.acted_for_and_held("o", None)  # a route that checks an org again
    clock.advance(1)
    with pytest.raises(RequestDeadlineError):
        write_deadline.check("a write")


def test_the_tenancy_middleware_draws_after_a_me_route_starts_its_request() -> None:
    """`me_route_measured` starts a request, which clears the deadline, so the tenancy
    middleware that draws it must run inside it."""
    from server.main import app
    from server.transport.http import me_route_measured
    from server.transport.tenancy_gate import TenancyMiddleware

    stack = app.user_middleware  # outermost first
    me = next(i for i, m in enumerate(stack) if m.kwargs.get("dispatch") is me_route_measured)
    held = next(i for i, m in enumerate(stack) if m.cls is TenancyMiddleware)
    assert me < held


# A request route that checks an org with `ensure_held` or `check_registry` alone draws the
# write deadline first; these callers draw none, and why.
_DRAW_NONE = {
    ("server/auth/authz.py", "_check_restricted"): "runs after the gate drew it",
    ("server/auth/source_registration.py", "_validate"): "after the gate, or in a worker pass",
    ("server/cli/_ch.py", "check_orgs"): "a CLI command",
    ("server/cli/instance_jobs.py", "_import"): "a worker pass",
}


def _draws_first(fn: ast.AST, name: str) -> bool | None:
    """Whether `fn` calls `write_deadline.start()` on a line before its first call of
    `name`; None when it does not call `name`."""
    checks, starts = [], []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        if ast.unparse(node.func) == "write_deadline.start":
            starts.append(node.lineno)
        elif ast.unparse(node.func).split(".")[-1] == name:
            checks.append(node.lineno)
    if not checks:
        return None
    return bool(starts) and min(starts) < min(checks)


def _calls(name: str) -> list[tuple[str, str, bool]]:
    """(file, function, draws first) for each function in server/ that calls `name`."""
    found = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            draws = _draws_first(fn, name)
            if draws is not None:
                found.append((str(path.relative_to(ROOT)), fn.name, draws))
    return found


def test_every_request_route_that_checks_an_org_draws_the_deadline_first() -> None:
    undrawn = {
        (file, fn)
        for name in ("ensure_held", "check_registry")
        for file, fn, draws in _calls(name)
        if not draws and fn not in ("ensure_held", "check_registry")
    }
    assert undrawn == set(_DRAW_NONE)


def test_a_route_that_draws_after_its_check_is_found() -> None:
    late = ast.parse(
        "async def route(org):\n"
        "    await tenancy.ensure_held(org, None)\n"
        "    write_deadline.start()\n"
    )
    first = ast.parse(
        "async def route(org):\n"
        "    write_deadline.start()\n"
        "    await tenancy.ensure_held(org, None)\n"
    )
    assert _draws_first(late, "ensure_held") is False
    assert _draws_first(first, "ensure_held") is True


def test_every_insert_past_the_client_checks_the_deadline() -> None:
    """The driver's own insert skips CHClient's per-attempt check, so the function that
    calls it makes one."""
    unchecked = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        if path == ROOT / "server/core/ch.py":
            continue
        for fn in ast.walk(ast.parse(path.read_text())):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            source = ast.unparse(fn)
            if ".client.insert(" in source and "write_deadline.check(" not in source:
                unchecked.append(f"{path.relative_to(ROOT)}:{fn.name}")
    assert unchecked == []


@pytest.fixture
def erasures(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The erasure ledger's checkpoints, refused past the deadline as CHClient refuses an
    insert, and the runs of the saga's steps, each of which takes two seconds unless it is
    stopped."""
    seen: dict[str, list[Any]] = {"checkpoints": [], "steps": []}

    async def checkpoint(row: Any) -> None:
        write_deadline.check("a checkpoint insert")
        seen["checkpoints"].append(row["status"])

    async def nothing(*args: Any, **kwargs: Any) -> None:
        return None

    async def steps(*args: Any) -> None:
        seen["steps"].append("started")
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            seen["steps"].append("stopped")
            raise
        seen["steps"].append("ran to its end")

    monkeypatch.setattr(saga.erasure_ledger, "insert_request_checkpoint", checkpoint)
    monkeypatch.setattr(saga.audit, "emit", nothing)
    monkeypatch.setattr(saga.webhooks, "announce_erasure", nothing)
    monkeypatch.setattr(saga, "_run_steps", steps)
    return seen


def _erasure() -> ErasureRequestInput:
    return ErasureRequestInput(
        org="o",
        scope_type="namespace_list",
        scope_value='{"namespaces": ["n"], "purge": true}',
        requester="u",
        purge=True,
    )


async def test_an_erasure_a_call_runs_stops_before_the_deadline_for_the_recovery_worker(
    clock: ManualClock, erasures: dict[str, list[Any]]
) -> None:
    """It answers `in_progress` and leaves its registered row to erasure_recovery."""
    from server.auth.context import set_current_auth

    set_current_auth(None)
    write_deadline.start()
    clock.advance(R - write_deadline.HANDOFF_BEFORE_DEADLINE_S - 0.01)
    out = await handlers.handle_erasure_request(_erasure())
    assert out.status == "in_progress" and out.purge
    assert erasures == {"checkpoints": ["in_progress"], "steps": ["started", "stopped"]}


async def test_a_call_writes_what_follows_its_stopped_erasure(
    monkeypatch: pytest.MonkeyPatch, erasures: dict[str, list[Any]]
) -> None:
    """The time a stopped erasure leaves is the call's: collection.delete's removal of the
    collection, then its audit and replay rows. On the process clock, with the hand-off
    half a second after the call is admitted."""
    from server.auth.context import set_current_auth
    from server.identity.api.models_collections import CollectionDeleteInput
    from server.identity.app import collections
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import _common

    written: list[str] = []

    async def remove(org: str, namespace: str) -> Any:
        write_deadline.check("the collection's removal")  # as its insert does
        written.append("removal")
        return SimpleNamespace(deleted=True)

    async def audit_row(**kwargs: Any) -> None:
        written.append("audit")

    async def replay_row(*args: Any, **kwargs: Any) -> None:
        written.append("replay")

    monkeypatch.setattr(collections, "resolve_subject", lambda: "u")
    monkeypatch.setattr(collections, "delete_namespace", remove)
    monkeypatch.setattr(_common, "emit_op_audit", audit_row)
    monkeypatch.setattr(idempotency, "store", replay_row)
    monkeypatch.setattr(
        write_deadline, "DEADLINE_S", write_deadline.HANDOFF_BEFORE_DEADLINE_S + 0.5
    )
    set_current_auth(None)
    write_deadline.start()
    delete = CollectionDeleteInput(org="o", namespace="col-x")
    out = await collections.handle_collection_delete(delete)
    assert out.erasure_status == "in_progress" and out.deleted
    assert erasures["steps"] == ["started", "stopped"]
    await post_rows.post_handler_rows(
        OPERATIONS_BY_NAME["collection.delete"],
        transport="http",
        request_id="r",
        org="o",
        namespace="col-x",
        agent="a",
        actor="u",
        input_obj=delete,
        elapsed_ms=1,
        response_body=out.model_dump(mode="json"),
        idem=(idempotency.Scope(key="k", org="o", subject="u"), "h"),
        replay_headers={},
    )
    assert written == ["removal", "audit", "replay"]


async def test_a_stopped_erasure_answers_with_the_steps_it_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Those its last checkpoint lists, not only those an earlier run finished."""
    saga_runner(monkeypatch)
    checkpoints: list[list[str]] = []

    async def checkpoint(row: Any) -> None:
        checkpoints.append(list(row["steps_completed"]))

    traced = saga._do_step
    calls = 0

    async def fourth_step_hangs(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 4:
            await asyncio.Event().wait()  # until the hand-off stops it
        return await traced(**kwargs)

    monkeypatch.setattr(saga.erasure_ledger, "insert_request_checkpoint", checkpoint)
    monkeypatch.setattr(saga, "_do_step", fourth_step_hangs)
    monkeypatch.setattr(write_deadline, "DEADLINE_S", write_deadline.HANDOFF_BEFORE_DEADLINE_S + 1)
    write_deadline.start()
    inp, row, erasure_id, now = await saga.begin_erasure(
        ErasureRequestInput(org="o", scope_type="namespace", scope_value="A", requester="u")
    )
    out = await saga.run_saga(
        input=inp, row=row, erasure_id=erasure_id, requested_at=now, previously_completed=set()
    )
    assert out.status == "in_progress"
    assert len(out.steps_completed) == 3 and out.steps_completed == checkpoints[-1]


async def test_a_hand_off_point_that_passes_during_the_receipt_does_not_stop_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga whose steps ended writes its terminal rows in the time left: it answers
    `completed` (the runner checks it) with its audit receipt written."""
    run = saga_runner(monkeypatch)
    audits: list[str] = []

    async def emit(**kwargs: Any) -> None:
        if kwargs["event_type"] == "erasure.completed":
            left = write_deadline.left_s()
            assert left is not None
            await asyncio.sleep(left - write_deadline.HANDOFF_BEFORE_DEADLINE_S + 0.05)
        audits.append(kwargs["event_type"])

    monkeypatch.setattr(saga.audit, "emit", emit)
    monkeypatch.setattr(write_deadline, "DEADLINE_S", write_deadline.HANDOFF_BEFORE_DEADLINE_S + 1)
    write_deadline.start()
    await run("namespace", "A")
    assert audits == ["erasure.started", "erasure.completed"]


async def test_a_timeout_inside_the_saga_is_not_taken_for_the_hand_off(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def steps(*args: Any) -> Any:
        raise TimeoutError("a statement")

    monkeypatch.setattr(saga, "_run_steps", steps)
    write_deadline.start()
    with pytest.raises(TimeoutError, match="a statement"):
        await saga.run_saga(
            input=_erasure(),
            row={},  # type: ignore[typeddict-item]
            erasure_id="e",
            requested_at=datetime.now(UTC),
            previously_completed=set(),
        )


async def test_a_purge_registered_after_retiring_a_repository_survives_the_deadline(
    clock: ManualClock, erasures: dict[str, list[Any]]
) -> None:
    """code.repo.remove has retired the repository, so a retry could not start the purge:
    the registration is not refused. The saga it spawns is held to the deadline, so it does
    not start and is left to the recovery worker."""
    _past(clock)
    erasure_id = await saga.run_erasure_detached(_erasure())
    (task,) = [t for t in saga._DETACHED if t.get_name() == f"erasure-{erasure_id[:8]}"]
    assert await task is True
    assert erasures == {"checkpoints": ["in_progress"], "steps": []}
    with pytest.raises(RequestDeadlineError):  # the lift ends with the registration
        write_deadline.check("a write")


async def test_a_marked_calls_ledger_row_is_written_past_the_deadline(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its answer waits for the row, so refusing it would withhold a read's answer."""
    rows: list[str] = []

    async def insert(table: str, data: Any, **kwargs: Any) -> None:
        write_deadline.check("an insert")  # as CHClient's attempt does
        rows.append(table)

    monkeypatch.setattr(events, "get_client", lambda: SimpleNamespace(insert=insert))
    monkeypatch.setattr(events, "for_this_cell", lambda event: event)
    event = events.AgentEvent(
        ts=datetime.now(UTC),
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        operation="knowledge.search",
        request_id="r",
        latency_ms=1,
        success=True,
        kind="request",
        mirror_marked=True,
    )
    _past(clock)
    with private_work():
        await events.write_marked_request_event(event)
    assert rows == ["loom.agent_events_private"]
    with pytest.raises(RequestDeadlineError):  # the lift ends with the row
        write_deadline.check("a write")


async def test_post_handler_rows_past_the_deadline_are_not_started(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import _common

    started: list[str] = []

    async def emit(**kwargs: Any) -> None:
        started.append(kwargs["op_name"])

    monkeypatch.setattr(_common, "emit_op_audit", emit)
    monkeypatch.setattr(_common, "emit_budget_violation", emit)
    op = OPERATIONS_BY_NAME["memory.set"]
    _past(clock)
    await post_rows.post_handler_rows(
        op,
        transport="http",
        request_id="r",
        org="o",
        namespace="n",
        agent="a",
        actor="u",
        input_obj=None,
        elapsed_ms=10_000_000,
        response_body={},
        idem=(None, None),
        replay_headers={},
    )
    assert started == []


def _probe(monkeypatch: pytest.MonkeyPatch, clock: ManualClock, *, writes: bool) -> Any:
    from tests.unit.mcp_probe import serve_probe

    async def handler(inp: Any) -> Any:
        clock.advance(R)  # the handler outlives the deadline, then reads, or writes
        if writes:
            await ch_mod.get_client().insert("loom.memory", [{"org": "acme"}])
        return None

    return serve_probe(monkeypatch, handler=handler)


def test_an_op_that_writes_past_the_deadline_answers_504_on_both_transports(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.transport import mcp_call
    from tests.unit.mcp_probe import PATH, TOOL

    probe = _probe(monkeypatch, clock, writes=True)
    r = probe["http"].post(PATH, json={}, headers={"Authorization": "Bearer alice"})
    assert r.status_code == 504, r.text
    assert r.json()["detail"]["code"] == "REQUEST_DEADLINE"
    out = asyncio.run(
        mcp_call._call_tool(1, {"name": TOOL, "arguments": {}}, auth=probe["tokens"]["alice"])
    )
    assert out["error"]["data"]["code"] == "REQUEST_DEADLINE"


def test_an_op_that_only_reads_past_the_deadline_answers(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.mcp_probe import PATH

    probe = _probe(monkeypatch, clock, writes=False)
    r = probe["http"].post(PATH, json={}, headers={"Authorization": "Bearer alice"})
    assert r.status_code == 200, r.text


def test_a_stream_runs_on_past_the_deadline(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    """A streamed answer keeps reading and sending after the deadline, and its request tail
    settles after it too."""
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse
    from fastapi.testclient import TestClient

    client, fake = driver
    settled: list[bool] = []
    app = FastAPI()

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        await tenancy.acted_for_and_held("o", None)

        async def chunks() -> AsyncIterator[bytes]:
            async with request_tail.streaming_scope():
                for i in range(3):
                    clock.advance(R / 2)
                    rows = await client.query_all("SELECT 1 AS v")
                    yield f"{i}:{rows[0]['v']}\n".encode()

                async def settle() -> None:
                    settled.append(write_deadline.passed())

                request_tail.defer(settle)

        return StreamingResponse(chunks(), media_type="text/event-stream")

    app.add_middleware(request_tail.RequestTailMiddleware)
    r = TestClient(app).get("/stream")
    assert r.status_code == 200 and r.text == "0:1\n1:1\n2:1\n"
    assert settled == [True]
