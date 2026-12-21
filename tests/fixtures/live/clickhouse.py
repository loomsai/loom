"""A stored ClickHouse registration and a client whose answer bodies a test scripts, for the
ClickHouse runner's tests: each statement's body comes in the chunks given, and an error in
them is raised where it stands. The client answers each estimate with the rows a test sets,
and each kill as a target does: a statement still running is stopped and listed, one that
ended answers no row."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from typing import Any, Final

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core.datetimes import naive_utc_now_ms
from server.live.app import registrations
from server.live.app.engines import clickhouse
from server.live.app.engines.clickhouse import KILL_SQL
from server.live.app.registrations import Pinned
from server.live.domain.model import Operation, Param, Registration, SourceRow
from tests.fixtures.live.registrations import registration

# A chunk, or a whole script, that never arrives: the statement waits until it is killed,
# then fails as a cancelled statement does.
HANG: Final = object()
CANCELLED: Final = "Code: 394. DB::Exception: Query was cancelled. (QUERY_WAS_CANCELLED)"

OBJECTS_JSON = (
    '[{"object":"db.events","columns":[{"name":"day","type":"Date"},'
    '{"name":"service","type":"String"}]}]'
)


def clickhouse_registration(name: str = "events", **kw: Any) -> Registration:
    return registration(name, engine="clickhouse", **kw)


def source_row(reg: Registration, **kw: Any) -> SourceRow:
    """The stored row `reg` was resolved from: the same id and generation."""
    now = naive_utc_now_ms()
    columns = {f: "" for f in SourceRow.__dataclass_fields__} | {
        "org": reg.org,
        "namespace": reg.namespace,
        "source_name": reg.source_name,
        "source_id": reg.source_id,
        "generation": reg.generation,
        "version": 1,
        "deleted": 0,
        "engine": "clickhouse",
        "credential_mode": "service",
        "host": "ch.example.com",
        "port": 8443,
        "secure": 1,
        "database": "db",
        "login": "loom_reader",
        "credential_enc": "sealed",
        "replica_hosts": [],
        "objects": ["db.events"],
        "objects_json": OBJECTS_JSON,
        "attested_objects": [],
        "value_columns": [],
        "ad_hoc_sql": 0,
        "cluster_reads": 0,
        "limits_json": json.dumps({"max_execution_s": reg.limits.max_execution_s}),
        "active_spec": reg.active_spec,
        "check_state": "ready",
        "server_version": "25.8.1.1",
        "checked_at": now,
        "check_ok_at": now,
        "created_at": now,
        "updated_at": now,
    }
    return SourceRow.of(columns | kw)


def ch_operation(
    op_id: str = "daily",
    *,
    columns: Sequence[tuple[str, str]] = (("day", "Date"), ("n", "UInt64")),
    params: Sequence[Param] = (Param("service", "string", required=True),),
    audience: tuple[str, ...] = (),
) -> Operation:
    return Operation(
        id=op_id,
        kind="query",
        title="Daily counts",
        description="Rows per day.",
        audience=audience,
        body={"sql": "SELECT day, count() AS n FROM db.events WHERE service = {service:String}"},
        params=tuple(params),
        columns=tuple(columns),
        golden_params={"service": "api"},
    )


class Body:
    """One statement's answer body: its chunks in order, an error among them raised where
    it stands, `HANG` waiting until the statement is killed, and an `asyncio.Event`
    holding the chunks after it until it is set. Closing it ends the statement on the
    target, and is recorded."""

    def __init__(
        self, chunks: Sequence[bytes | BaseException | object], killed: asyncio.Event, end: Any
    ) -> None:
        self._chunks = list(chunks)
        self._killed = killed
        self._end = end
        self.closed = False

    async def __aenter__(self) -> Body:
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.closed = True
        self._end()

    def __aiter__(self) -> Body:
        return self

    async def __anext__(self) -> bytes:
        if not self._chunks:
            raise StopAsyncIteration
        chunk = self._chunks.pop(0)
        if chunk is HANG:
            await self._killed.wait()
            raise DatabaseError(CANCELLED)
        if isinstance(chunk, asyncio.Event):
            await chunk.wait()
            return await self.__anext__()
        if isinstance(chunk, BaseException):
            raise chunk
        assert isinstance(chunk, bytes)
        return chunk


def _rows(rows: Sequence[Mapping[str, Any]]) -> bytes:
    return b"".join(json.dumps(dict(r)).encode() + b"\n" for r in rows)


class ScriptedClient:
    """A client whose run statements answer the scripted bodies in order, the last one
    repeating: a body in one chunk, or its chunks. A body that is an error is raised by
    the call itself, as an HTTP error status is, and `HANG` holds the call until its
    statement is killed. `estimate` is what each `EXPLAIN ESTIMATE` answers, rows or an
    error; `kill_error`, when set, is what each kill raises."""

    def __init__(
        self,
        *bodies: bytes | Sequence[bytes | BaseException | object] | BaseException | object,
        estimate: Sequence[Mapping[str, Any]] | BaseException = (),
    ) -> None:
        self.bodies = list(bodies)
        self.estimate = estimate
        self.kill_error: BaseException | None = None
        self.calls: list[dict[str, Any]] = []
        # Every other statement (estimates and kills), in order.
        self.queries: list[dict[str, Any]] = []
        self.opened: list[Body] = []
        self.closed = False
        # The run statements the target runs now, by query id, each set once killed.
        self.running: dict[str, asyncio.Event] = {}
        # Set once a run statement reached the target.
        self.started = asyncio.Event()

    async def raw_stream(self, sql: str, **kwargs: Any) -> Body:
        self.calls.append({"sql": sql, **kwargs})
        qid = str(kwargs.get("settings", {}).get("query_id", ""))
        script = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]
        if isinstance(script, BaseException):
            raise script
        killed = self.running[qid] = asyncio.Event()
        self.started.set()
        if script is HANG:
            try:
                await killed.wait()
            finally:
                self.running.pop(qid, None)
            raise DatabaseError(CANCELLED)
        chunks = [script] if isinstance(script, bytes) else list(script)  # type: ignore[call-overload]
        body = Body(chunks, killed, lambda: self.running.pop(qid, None))
        self.opened.append(body)
        return body

    async def raw_query(self, sql: str, **kwargs: Any) -> bytes:
        self.queries.append({"sql": sql, **kwargs})
        if sql.startswith("EXPLAIN ESTIMATE "):
            if isinstance(self.estimate, BaseException):
                raise self.estimate
            return _rows(self.estimate)
        assert sql == KILL_SQL, sql
        if self.kill_error is not None:
            raise self.kill_error
        qid = kwargs["parameters"]["qid"]
        killed = self.running.get(qid)
        if killed is None:
            return b""
        killed.set()
        return _rows([{"kill_status": "finished", "query_id": qid, "user": "loom_reader"}])

    def kills(self) -> list[str]:
        """The query ids of the kills sent, in order."""
        return [q["parameters"]["qid"] for q in self.queries if q["sql"] == KILL_SQL]

    async def close(self) -> None:
        self.closed = True


def serve(monkeypatch: pytest.MonkeyPatch, row: SourceRow, held: ScriptedClient) -> ScriptedClient:
    """`held` as the client of every ClickHouse leg and kill, with `row` as the stored row
    and a vetted address behind each of its hosts. `held.built` lists each client built,
    by its target."""
    built: list[dict[str, Any]] = []

    async def leg_row(_: Any) -> SourceRow:
        return row

    async def pin(row: Any, host: str | None = None) -> Pinned:
        return Pinned(host or row.host, "203.0.113.7", "")

    async def build(target: Any, **kw: Any) -> ScriptedClient:
        built.append({**target, **kw})
        return held

    monkeypatch.setattr(registrations, "leg_row", leg_row)
    monkeypatch.setattr(registrations, "pin", pin)
    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", build)
    monkeypatch.setattr(clickhouse, "unseal", lambda purpose, sealed: "secret")
    held.built = built  # type: ignore[attr-defined]
    return held


def compact(header: Sequence[tuple[str, str]], *rows: Sequence[Any]) -> bytes:
    """A `JSONCompactEachRowWithNamesAndTypes` body."""
    lines = [json.dumps([n for n, _ in header]), json.dumps([t for _, t in header])]
    lines += [json.dumps(list(r)) for r in rows]
    return ("\n".join(lines) + "\n").encode()
