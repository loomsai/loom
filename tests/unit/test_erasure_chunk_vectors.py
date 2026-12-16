"""The erasure step of loom.chunk_vectors, through a stub client.

A defect these fail on: a drop ClickHouse refuses above its size limit, a caller's
value rendered into the statement, a user erasure that leaves a namespace holding the
user's vectors, a row deleted one by one (which stops the graph of its part), an
`ALTER` issued against an empty table, a drop with no reset request before or after
it, a drop inside a fill statement's time limit, a user erasure that reads which
namespaces hold the user while a fill statement of the org can still commit, a user
erasure that sleeps a second time limit before its drop, a user erasure that drops a
partition a search may still read, and a namespace erasure that leaves its index
state. CH-free; the statements run on a real ClickHouse in
tests/integration/test_erasure_chunk_vectors.py.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.erasure.app import saga_steps
from server.erasure.store import census as erasure_census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_index_vectors as steps
from server.erasure.store.predicates import UID
from server.erasure.workers.recovery import RecoveryConfig
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.workers import registry

S = index_state.sql(DOCUMENT_INDEX)


class _StubCH:
    """Answers the partition read with `partitions`; records every statement."""

    def __init__(self, partitions: list[tuple[str, int]]) -> None:
        self.partitions = partitions
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.reads.append((sql, params or {}))
        return [{"partition_id": pid, "n": n} for pid, n in self.partitions]

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params or {}))


_A, _B = "043f26609d5709f21cfcebdd4a4c0d07", "c710c13928c84fa5333df81d2afde458"


def test_the_drop_carries_the_size_limit_setting() -> None:
    """ClickHouse refuses a partition drop above `max_partition_size_to_drop` unless the
    statement lifts the limit; the id is bound, never rendered."""
    ch = _StubCH([(_A, 3)])
    n = asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert n == 3
    assert ch.executed == [
        (
            "ALTER TABLE loom.chunk_vectors DROP PARTITION ID {partition_id:String} "
            "SETTINGS max_partition_size_to_drop = 0",
            {"partition_id": _A},
        )
    ]
    # nothing of the scope is in the statement text
    assert "ns" not in ch.executed[0][0].split() and "'" not in ch.executed[0][0]


def test_the_partitions_are_read_under_the_scopes_own_predicate() -> None:
    ch = _StubCH([(_A, 1), (_B, 2)])
    assert asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch)) == 3
    ((sql, params),) = ch.reads
    assert sql == (
        "SELECT _partition_id AS partition_id, count() AS n FROM loom.chunk_vectors "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "GROUP BY _partition_id ORDER BY _partition_id"
    )
    assert params == {"org": "o", "ns": "ns"}
    assert [p["partition_id"] for _, p in ch.executed] == [_A, _B]

    # a list of namespaces (a namespace and its mirrors) is one read over the list
    ch = _StubCH([(_A, 1)])
    asyncio.run(steps.drop_partitions_by_namespace("o", ["a", "b"], ch=ch))
    ((sql, params),) = ch.reads
    assert "org = {org:String} AND namespace IN {ns:Array(String)}" in sql
    assert params == {"org": "o", "ns": ["a", "b"]}


@pytest.mark.parametrize(
    "partition_id",
    ["all", "", "2026-01", "ab'; DROP TABLE loom.chunks --", "0A1B", "0a1b ", "('o','n','m')"],
)
def test_a_partition_id_that_is_not_hexadecimal_is_refused(partition_id: str) -> None:
    """Refused before any drop, the well-formed ids of the same read included."""
    ch = _StubCH([(_A, 1), (partition_id, 1)])
    with pytest.raises(ValueError, match="not hexadecimal"):
        asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert ch.executed == []


def test_the_user_scope_reads_each_namespace_that_holds_the_user() -> None:
    """The step drops every partition of each namespace of the org that holds a row of
    the user, so the whole namespace's index leaves, not only the user's rows."""

    class _Namespaces(_StubCH):
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            self.reads.append((sql, params or {}))
            return [{"namespace": "shared"}, {"namespace": "alices"}]

    ch = _Namespaces([])
    assert asyncio.run(steps.namespaces_of_user("o", "alice", ch=ch)) == ["shared", "alices"]
    ((sql, params),) = ch.reads
    assert sql == (
        "SELECT DISTINCT namespace FROM loom.chunk_vectors "
        "WHERE org = {org:String} AND user_id = {uid:String} ORDER BY namespace"
    )
    assert params == {"org": "o", "uid": "alice"}


def test_an_empty_table_issues_no_alter() -> None:
    for run in (
        steps.drop_partitions_by_namespace("o", "ns", ch=_StubCH([])),
        steps.drop_partitions_by_namespace("o", ["a", "b"], ch=_StubCH([])),
    ):
        assert asyncio.run(run) == 0
    ch = _StubCH([])
    asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert len(ch.reads) == 1 and ch.executed == []


def test_no_row_of_the_table_is_deleted_one_by_one() -> None:
    """A deleted row stops ClickHouse searching the graph of its part: the module holds
    no row delete, lightweight or by mutation, and the one delete of the step is on the
    state table."""
    import inspect

    source = inspect.getsource(steps)
    assert "DELETE FROM" not in source and " DELETE WHERE" not in source
    assert "run_lightweight_delete" not in source and "run_mutation" not in source
    assert "loom.chunk_vectors" not in sum(erasure_census.STEP_ONLY_TABLES.values(), ())
    assert erasure_census.STEP_ONLY_TABLES["chunk_vectors.drop"] == ("loom.chunk_vector_state",)


def test_the_step_follows_the_chunk_step_in_both_scopes_and_owns_its_census_row() -> None:
    for saga in (saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS):
        names = [name for name, _ in saga]
        at = names.index("chunks.supersede")
        # The postings step is between the two: it reads neither loom.chunks nor the
        # index table, so the drop still follows the chunks its rows are copies of.
        assert names[at : at + 3] == ["chunks.supersede", "chunk_terms.erase", "chunk_vectors.drop"]
    assert (
        dict(saga_steps.USER_STEPS)["chunk_vectors.drop"]
        is saga_steps._step_drop_chunk_vectors_by_user
    )
    assert (
        dict(saga_steps.NAMESPACE_STEPS)["chunk_vectors.drop"]
        is saga_steps._step_drop_chunk_vectors_by_ns
    )
    (row,) = [s for s in erasure_census._CENSUS if s.table == "loom.chunk_vectors"]
    # every row counts, in both scopes
    assert row.user_pred == UID
    assert (row.ns_step, row.user_step) == ("chunk_vectors.drop", "chunk_vectors.drop")
    for scope in ("namespace", "user_id"):
        assert erasure_census.step_owners(scope)["chunk_vectors.drop"] == ("loom.chunk_vectors",)
        assert erasure_census.steps_to_reopen({"loom.chunk_vectors": 1}, scope) == {
            "chunk_vectors.drop"
        }
    assert erasure_census.classified_tables()["loom.chunk_vector_state"] == "step_only"


# ---------------------------------------------------------------------------
# The saga step: the reset requests, the wait and the state rows
# ---------------------------------------------------------------------------


class _SagaCH:
    """The client a saga step reads and writes through: the user's namespaces, the
    pending drops, the wait and one partition per namespace; every call in order."""

    def __init__(
        self,
        *,
        user: list[str] = (),
        pending: list[str] = (),
        wait_ms: int = 0,
        org_wait_ms: int = 0,
        state: int = 0,
    ) -> None:
        self.user, self.pending, self.wait_ms, self.state = user, pending, wait_ms, state
        self.org_wait_ms = org_wait_ms
        self.events: list[tuple[str, dict[str, Any]]] = []
        # The reads of the wait over every namespace of the org, kept apart.
        self.org_waits: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if sql == steps.USER_NAMESPACES:
            return [{"namespace": ns} for ns in self.user]
        if sql == S.pending_drops:
            return [{"namespace": ns} for ns in self.pending]
        assert sql.startswith("SELECT _partition_id AS partition_id"), sql
        self.events.append(("partitions", dict(params or {})))
        scope = params["ns"] if isinstance(params["ns"], list) else [params["ns"]]
        return [{"partition_id": f"{i:032x}", "n": 2} for i, _ in enumerate(scope)]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        if sql == S.fill_wait:
            self.events.append(("wait_read", dict(params or {})))
            return {"wait_ms": self.wait_ms}
        if sql == S.fill_wait_org:
            self.org_waits.append(dict(params or {}))
            return {"wait_ms": self.org_wait_ms}
        assert sql.startswith("SELECT count() AS n FROM loom.chunk_vector_state WHERE "), sql
        return {"n": self.state}

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        kind = {S.write_reset: "reset", steps.DROP_PARTITION: "drop"}[sql]
        self.events.append((kind, dict(params or {})))

    def order(self) -> list[str]:
        return [kind for kind, _ in self.events]


@pytest.fixture
def saga(monkeypatch: pytest.MonkeyPatch):
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    def install(ch: _SagaCH) -> tuple[_SagaCH, list[float], Any]:
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        return ch, slept, sleep

    return install


async def test_the_user_scope_writes_a_reset_before_and_after_the_drop(saga: Any) -> None:
    """Each namespace that holds the user gets a reset that marks its drop as to come,
    then the drop of its partitions, then a reset that marks it done: a build that
    overlapped the drop names an older request than the newest. A search that read
    the state before the first reset reads the index for a cache period and a
    candidate read more, so the drop waits that long after it: the other users'
    chunks of the namespace are not missing from such a search."""
    ch, slept, _ = saga(_SagaCH(user=["alices", "shared"]))

    async def sleep(seconds: float) -> None:
        ch.events.append(("sleep", {"seconds": seconds}))

    dropped = await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)

    assert dropped == 4
    assert ch.order() == ["reset", "sleep", "partitions", "drop", "drop", "reset"]
    assert ch.events.pop(1)[1] == {"seconds": vi.SEARCH_HOLD_SECONDS}
    first, last = ch.events[0][1], ch.events[-1][1]
    assert first == {
        "org": "o",
        "ns": ["alices", "shared"],
        "detail": '{"drop": "pending", "reason": "erasure"}',
        "actor": "process:erasure",
    }
    assert last == {**first, "detail": '{"drop": "done", "reason": "erasure"}'}
    assert ch.events[1][1] == {"org": "o", "ns": ["alices", "shared"]}
    assert slept == []  # no build row: no fill to wait for


async def test_a_user_with_no_vector_and_no_pending_drop_writes_nothing(saga: Any) -> None:
    ch, slept, sleep = saga(_SagaCH())
    assert await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep) == 0
    assert ch.events == [] and slept == []


async def test_the_user_scope_waits_out_every_fill_of_the_org_before_it_reads_the_namespaces(
    saga: Any,
) -> None:
    """A fill statement that started 30 s ago in a namespace whose index holds no row
    of the user yet may have read the user's chunks before the erasure stamped them.
    The step waits out the statement's time limit before it reads which namespaces
    hold the user, so the namespace the statement filled meanwhile is dropped too."""
    ch, slept, _ = saga(_SagaCH(org_wait_ms=90_000))

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        ch.user = ["filling"]  # the statement commits the user's vectors meanwhile

    assert await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep) == 2

    assert slept == [90.0, vi.SEARCH_HOLD_SECONDS] and ch.org_waits == [{"org": "o"}]
    assert ch.order() == ["reset", "partitions", "drop", "reset"]
    assert ch.events[0][1]["ns"] == ["filling"]
    assert S.fill_wait_org == S.fill_wait.replace(" AND namespace IN {ns:Array(String)}", "")


async def test_a_resumed_user_step_writes_the_second_reset(saga: Any) -> None:
    """A saga that stopped after its drop finds no row of the user; the namespaces
    whose first reset still says the drop is to come get the drop and the second
    reset all the same."""
    ch, slept, sleep = saga(_SagaCH(pending=["shared"]))
    await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)
    assert ch.order() == ["reset", "partitions", "drop", "reset"]
    assert ch.events[-1][1]["ns"] == ["shared"]
    assert ch.events[-1][1]["detail"] == '{"drop": "done", "reason": "erasure"}'


async def test_the_step_waits_out_a_recent_fill(saga: Any) -> None:
    """A fill statement that read a chunk before the erasure reached it may still
    commit: the drop waits what is left of the statement's time limit. The user scope
    waits for a fill once, on the fill starts of the org, before its first reset: a
    fill statement of one of its namespaces that is still running then began after
    the erasure reached `chunks`, so the step does not wait for it, and its other
    sleep is the searches'. The namespace scope waits on its namespaces' fill
    starts."""
    ch, slept, sleep = saga(_SagaCH(user=["shared"], org_wait_ms=37_250, wait_ms=120_000))
    await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)
    assert slept == [37.25, vi.SEARCH_HOLD_SECONDS]
    assert ch.order() == ["reset", "partitions", "drop", "reset"]

    ch, slept, sleep = saga(_SagaCH(wait_ms=120_000))
    del slept[:]
    await saga_steps._step_drop_chunk_vectors_by_ns("o", ["team", "acl-team"], sleep=sleep)
    assert slept == [120.0]
    assert ch.order() == ["wait_read", "partitions", "drop", "drop"]
    assert ch.events[0][1] == {"org": "o", "ns": ["team", "acl-team"]}

    # no build filled inside the limit: the step does not sleep at all
    ch, slept, sleep = saga(_SagaCH(wait_ms=0))
    del slept[:]
    await saga_steps._step_drop_chunk_vectors_by_ns("o", "team", sleep=sleep)
    assert slept == []


async def test_the_steps_longest_sleep_is_inside_the_recovery_pass(saga: Any) -> None:
    """The recovery worker runs a resumed saga inside its pass, and starts a second
    copy of a saga whose step is older than its stale threshold. The step sleeps one
    fill time limit at most, and in the user scope the time a search may still read
    the index, which together are inside both."""
    limit_ms = vi.FILL_TIME_LIMIT_SECONDS * 1000
    ch, slept, sleep = saga(_SagaCH(user=["shared"], org_wait_ms=limit_ms, wait_ms=limit_ms))
    await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)
    of_user = [vi.FILL_TIME_LIMIT_SECONDS, vi.SEARCH_HOLD_SECONDS]
    assert slept == of_user
    await saga_steps._step_drop_chunk_vectors_by_ns("o", "team", sleep=sleep)
    assert slept[2:] == [vi.FILL_TIME_LIMIT_SECONDS]  # one sleep
    assert sum(of_user) < registry.pass_deadline_seconds("erasure_recovery")
    assert sum(of_user) < RecoveryConfig().stale_threshold_seconds


async def test_the_namespace_scope_deletes_the_state_rows(
    saga: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the drop, the namespace's method, reset and build rows leave with a
    lightweight delete under the scope's own predicate; no reset is written for a
    namespace that is going."""
    deleted: list[tuple[str, str, dict[str, Any]]] = []

    async def lightweight(table: str, *, where: str, params: dict[str, Any], ch: Any) -> None:
        deleted.append((table, where, params))

    monkeypatch.setattr(erasure_mutations, "run_lightweight_delete", lightweight)
    ch, slept, sleep = saga(_SagaCH(state=3))

    assert await saga_steps._step_drop_chunk_vectors_by_ns("o", "team", sleep=sleep) == 2
    assert ch.order() == ["wait_read", "partitions", "drop"]
    assert deleted == [
        (
            "loom.chunk_vector_state",
            "org = {org:String} AND namespace = {ns:String}",
            {"org": "o", "ns": "team"},
        )
    ]

    # a namespace and its mirrors: one delete over the list
    del deleted[:]
    await saga_steps._step_drop_chunk_vectors_by_ns("o", ["team", "acl-team"], sleep=sleep)
    assert deleted == [
        (
            "loom.chunk_vector_state",
            "org = {org:String} AND namespace IN {ns:Array(String)}",
            {"org": "o", "ns": ["team", "acl-team"]},
        )
    ]

    # no state row: no delete is issued, so a step that runs again costs one count
    del deleted[:]
    ch, slept, sleep = saga(_SagaCH(state=0))
    await saga_steps._step_drop_chunk_vectors_by_ns("o", "team", sleep=sleep)
    assert deleted == []
