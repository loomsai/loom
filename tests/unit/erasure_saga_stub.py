"""A recording ClickHouse stub and a runner for whole erasure sagas: every count
answers one live row, so every step reaches every mutation it can issue."""

from __future__ import annotations

import contextvars
import json
import re
from typing import Any

import pytest

from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import saga
from server.erasure.store import census as erasure_census
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import steps_memory

_STEP: contextvars.ContextVar[str] = contextvars.ContextVar("step", default="")
_ALTER = re.compile(r"ALTER TABLE\s+(\S+)\s+(UPDATE|DELETE|DROP PARTITION)\b")
_LIGHT = re.compile(r"DELETE FROM\s+(\S+)")


class _AnyRow(dict[str, Any]):
    """A read row with a value in every column."""

    def __missing__(self, key: str) -> str | int:
        # h is a cityHash64; version an int the summary read parses; n a count;
        # target_key the hash of a link target's address; revision a turn map's key
        return 1 if key in ("h", "version", "n", "target_key", "top", "revision") else "x"


class _TraceCH:
    """One live row per count, one row for each scope read a step mutates by; every
    mutation is done at the first poll."""

    def __init__(self, trace: dict[str, list[tuple[str, str]]]) -> None:
        self.trace = trace
        # (step, table): a step's INSERT ... SELECT rewrite makes its rows stop matching.
        self.rewritten: set[tuple[str, str]] = set()
        self.executed: list[str] = []  # every statement sent to execute, in order
        self.inserted: list[str] = []  # the table of each row insert, in order

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> Any:
        if "system.tables" in sql:
            return {"engine": "KeeperMap"}
        if " AS keys" in sql:
            return {"keys": ["k"]}
        if "location != ''" in sql:  # originals in an object store: none here
            return {"stored": 0, "elsewhere": 0}
        if "count()" not in sql:
            return None
        # The count after the postings step's delete of term rows: the delete is done at
        # the first poll, so none is left and the step goes on to the chunk rows.
        if "count() AS term_rows" in sql:
            return {"term_rows": 0}
        # A rewrite adds newer versions: the older ones still match a count bound by version.
        done = "version <" not in sql and any(
            f"FROM {t} " in sql for step, t in self.rewritten if step == _STEP.get()
        )
        return {"n": 0 if done else 1}

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "system.mutations" in sql:
            if "is_done = 0" in sql:
                return []
            return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]
        if "FROM loom.legal_holds" in sql:
            # One released hold to scrub; an active one to mark is left to the step's own
            # tests (test_legal_hold_erasure), as its row is a whole hold.
            if "state = 'active'" in sql:
                return []
            return [
                {
                    "namespace": "a",
                    "hold_no": 1,
                    "placed_at": "2026-01-01 00:00:00.000",
                    "released_at": "2026-01-02 00:00:00.000",
                    "erased_at": None,
                    "version": 1,
                }
            ]
        if sql.startswith("SELECT group_id FROM loom.principal_groups"):
            return [{"group_id": "g"}]
        # A lineage scrub's round: one key until its stamp is written.
        if "AS top FROM loom.decision_sources" in sql:
            stamped = (_STEP.get(), "loom.decision_sources") in self.rewritten
            return [] if stamped else [_AnyRow()]
        if sql.startswith(("SELECT DISTINCT", "SELECT namespace,", "SELECT cityHash64")):
            return [_AnyRow()]
        if sql.startswith("SELECT _partition_id"):  # one partition holds the scope's rows
            return [{"partition_id": "0a1b", "n": 1}]
        if "blob_path" in sql and "loom.documents" in sql:
            return [{"source_uri": "doc://a", "blob_path": "o/a/blob"}]
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        """A row insert rewrites no row a count matches: recorded, not traced."""
        self.inserted.append(table)

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> None:
        if m := _ALTER.search(sql):
            entry = (m.group(2), m.group(1))
        elif m := _LIGHT.search(sql):
            entry = ("LIGHTWEIGHT", m.group(1))
        else:
            entry = ("OTHER", sql.split()[0])
            # A rewrite: its rows stop matching the count. The copy of a user's cancels
            # writes rows with no identity, outside the scope, and rewrites none of it.
            if sql.startswith("INSERT INTO ") and sql != steps_memory._KEEP_OTHERS_CANCELS:
                self.rewritten.add((_STEP.get(), sql.split()[2]))
        self.trace.setdefault(_STEP.get(), []).append(entry)
        self.executed.append(sql)


def saga_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`run(scope_type, scope_value)`: the saga's trace of (step, statements).
    `run.ch.executed` holds every statement, `run.last["out"]` the saga's result."""
    trace: dict[str, list[tuple[str, str]]] = {}
    order: list[str] = []
    last: dict[str, Any] = {}
    ch = _TraceCH(trace)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    async def _clean(*a: Any, **kw: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", _noop)
    monkeypatch.setattr("server.observability.audit.emit", _noop)
    monkeypatch.setattr("server.core.namespace_write_marks.bump", _noop)
    monkeypatch.setattr(erasure_census, "residue_census", _clean)

    real_do_step = saga._do_step

    async def _traced(*, step_name: str, **kw: Any) -> Any:
        order.append(step_name)
        token = _STEP.set(step_name)
        try:
            return await real_do_step(step_name=step_name, **kw)
        finally:
            _STEP.reset(token)

    monkeypatch.setattr(saga, "_do_step", _traced)

    async def _run(scope_type: str, scope_value: str) -> list[tuple[str, tuple[Any, ...]]]:
        order.clear()
        trace.clear()
        ch.executed.clear()
        inp = ErasureRequestInput(
            org="o", scope_type=scope_type, scope_value=scope_value, requester="ops"
        )
        inp, row, erasure_id, now = await saga.begin_erasure(inp)
        out = await saga.run_saga(
            input=inp,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=set(),
        )
        assert out.status == "completed", out.failure_reason
        assert [s.step for s in out.steps] == order
        last["out"] = out
        return [(name, tuple(trace.get(name, ()))) for name in order]

    _run.last = last  # type: ignore[attr-defined]
    _run.ch = ch  # type: ignore[attr-defined]
    return _run


def ns_list(external: bool) -> str:
    """A namespace_list scope value."""
    return json.dumps({"namespaces": ["a", "b"], "external": external})
