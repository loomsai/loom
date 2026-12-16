"""The fence between the postings worker and an erasure: the `chunk_terms.erase` step
waits what is left of `FENCE_SECONDS` since the newest fill start the `terms` rows of
its scope hold, then deletes. The wait is read on clickhouse-local against the state
table as schemas/schema.sql has it.

A defect these fail on: a step that deletes while a fill statement that read an erased
chunk can still write its postings, a user erasure that waits on some namespaces only,
a namespace erasure held up by another namespace's fill, a wait longer than the
recovery pass, and a wait that outlasts no fill statement.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.erasure.app import saga_steps
from server.erasure.store import steps_memory as steps
from server.erasure.workers.recovery import RecoveryConfig
from server.knowledge.domain import chunk_terms as terms
from server.workers import registry
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


class _SagaCH:
    """The client the step reads and deletes through: the wait of each scope, no user
    chunk row, and every call in order."""

    def __init__(self, *, wait_ms: int = 0, org_wait_ms: int = 0) -> None:
        self.wait_ms, self.org_wait_ms = wait_ms, org_wait_ms
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        if sql == steps.TERMS_FILL_WAIT:
            self.events.append(("wait_read", dict(params or {})))
            return {"wait_ms": self.wait_ms}
        if sql == steps.TERMS_FILL_WAIT_ORG:
            self.events.append(("org_wait_read", dict(params or {})))
            return {"wait_ms": self.org_wait_ms}
        self.events.append(("count", dict(params or {})))
        return {"n": 0, "term_rows": 0}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert sql == steps._user_chunk_rows(), sql
        self.events.append(("user_rows", dict(params or {})))
        return []

    def order(self) -> list[str]:
        return [kind for kind, _ in self.events]


@pytest.fixture
def saga(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(ch: _SagaCH) -> tuple[_SagaCH, Any]:
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

        async def sleep(seconds: float) -> None:
            ch.events.append(("sleep", {"seconds": seconds}))

        return ch, sleep

    return install


async def test_the_erase_step_waits_out_a_recent_fill(saga: Any) -> None:
    """A fill statement that began before `chunks.supersede` ended may have read an
    erased chunk, and its start is in a `terms` row: the step sleeps what is left of
    the fence before its first read of the postings. A user erasure waits on every
    namespace of the org, since any of them may hold the user's chunks; a namespace
    erasure on its own namespaces. With no fill inside the fence it does not sleep.
    Fails when the delete comes before the wait: the fill's rows land after it, and the
    erased words stay stored until a census reopens the step."""
    ch, sleep = saga(_SagaCH(org_wait_ms=37_250, wait_ms=130_000))
    assert await saga_steps._step_erase_chunk_terms_by_user("o", "alice", sleep=sleep) == 0
    assert ch.order() == ["org_wait_read", "sleep", "user_rows"]
    assert ch.events[0][1] == {"org": "o"}
    assert ch.events[1][1] == {"seconds": 37.25}

    ch, sleep = saga(_SagaCH(org_wait_ms=1, wait_ms=130_000))
    step = saga_steps._step_erase_chunk_terms_by_ns
    assert await step("o", ["team", "acl-team"], sleep=sleep) == 0
    assert ch.order()[:2] == ["wait_read", "sleep"] and set(ch.order()[2:]) == {"count"}
    assert ch.events[0][1] == {"org": "o", "ns": ["team", "acl-team"]}
    assert ch.events[1][1] == {"seconds": float(terms.FENCE_SECONDS)}

    ch, sleep = saga(_SagaCH())
    await saga_steps._step_erase_chunk_terms_by_user("o", "alice", sleep=sleep)
    await step("o", "team", sleep=sleep)
    assert "sleep" not in ch.order()
    # the steps of both sagas are the waiting ones
    assert dict(saga_steps.USER_STEPS)["chunk_terms.erase"] is (
        saga_steps._step_erase_chunk_terms_by_user
    )
    assert dict(saga_steps.NAMESPACE_STEPS)["chunk_terms.erase"] is step


def test_the_fence_outlasts_a_fill_and_fits_the_recovery_pass() -> None:
    """The step's one sleep is the fence at most. Fails when the fence is shorter than
    a fill statement's limit and the latest start the statement accepts (a statement
    stopped at its limit could still write after the delete), or longer than the
    recovery worker's pass or its stale threshold (a resumed saga would be cut, or run a
    second time beside itself)."""
    assert terms.FENCE_SECONDS > terms.FILL_SECONDS + terms.START_SLACK_SECONDS
    assert terms.FENCE_SECONDS < registry.pass_deadline_seconds("erasure_recovery")
    assert terms.FENCE_SECONDS < RecoveryConfig().stale_threshold_seconds


_TERMS_ROW = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, written_at) "
    "SELECT {org:String}, {ns:String}, {slot:String}, 'filling', {detail:String}, now64(3)"
)
_STARTED = "SELECT toString(now64(3, 'UTC') - toIntervalSecond({ago:Int32})) AS t"


@needs_clickhouse
def test_the_wait_is_what_is_left_of_the_fence(tmp_path: Path) -> None:
    """On ClickHouse's clock: nothing with no `terms` row or with one that never
    filled, nothing once the last fill started longer ago than the fence, the rest of
    the fence otherwise, the whole fence when the start cannot be read, and never for
    another org's row or another slot's."""
    run([ddl("chunk_vector_state")], "SELECT 1", path=tmp_path)

    def wait(*namespaces: str, org: str = "o") -> float:
        if namespaces:
            sql, params = steps.TERMS_FILL_WAIT, {"org": org, "ns": list(namespaces)}
        else:
            sql, params = steps.TERMS_FILL_WAIT_ORG, {"org": org}
        (row,) = run([], sql, params, path=tmp_path)
        return int(row["wait_ms"] or 0) / 1000

    def row(namespace: str, ago: int | None, *, org: str = "o", slot: str = terms.TERMS) -> None:
        detail = {}
        if ago is not None:
            detail = {terms.FILL_STARTED_AT: run([], _STARTED, {"ago": ago})[0]["t"]}
        params = {"org": org, "ns": namespace, "slot": slot, "detail": json.dumps(detail)}
        run([], _TERMS_ROW, params, path=tmp_path)

    assert wait() == wait("a") == 0.0  # no row at all
    row("idle", None)  # a namespace born after the view: no fill statement
    row("old", terms.FENCE_SECONDS + 60)
    assert wait() == wait("idle", "old") == 0.0
    row("recent", 100)
    assert 20.0 <= wait("recent") <= 30.0
    assert 20.0 <= wait() <= 30.0  # the user scope: the longest of the org
    assert wait("old", "idle") == 0.0  # another namespace's fill is not waited for
    row("recent", 5, org="other")
    row("built", 5, slot="build")  # the index build's fill start is its own step's
    assert 20.0 <= wait() <= 30.0
    assert 120.0 <= wait(org="other") <= 125.0
    run(
        [],
        _TERMS_ROW,
        {"org": "o", "ns": "garbled", "slot": terms.TERMS, "detail": '{"fill_started_at": "x"}'},
        path=tmp_path,
    )
    assert wait("garbled") == float(terms.FENCE_SECONDS)
