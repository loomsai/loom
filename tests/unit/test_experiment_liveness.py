"""The writes that change a hypothesis's evidence, heard once each: a version over a head
(`lifecycle.insert_versions_over_heads`) calls the registered hook for an experiment row
that starts or stops counting as evidence and for a hypothesis row made live over no live
head or reinstated by a rollback, also when a follow-up fails once the rows are in;
`memory.set` and bulk set (`kind_status.after_set`) add a hypothesis row over a row of
another type and leave it to a caller that sets its status itself. memory.clear hears each
page it tombstones, and a copy or a snapshot restore hears its rows as new; a set or bulk
set hears its landed rows when a follow-up then fails, and memory.delete_version's copy
above its tombstone is heard on ClickHouse. A status write, a set-aside or a retype that
changes no evidence calls nothing, a failing hook leaves the write, the hook writes as the
request's principal, prices the call by its `kinds` shape and keeps what it set for the
answer of a caller that sets its hypothesis's status itself, and the erasure step
recomputes the erased user's experiments, namespace by namespace, raising a failure of the
moment once each ran."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg_lease
from server.core.paths import REPO_ROOT
from server.memory import store as memory_repo
from server.memory.app import kind_status
from server.memory.domain.record_kinds import STATUS_BY as BY
from server.memory.store import lifecycle, pg_memory, refusals
from server.memory.store.rows import identity_key
from tests.unit.memory_rows import memory_head, projection_row

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC).replace(tzinfo=None)
EXP, HYP = "exp:latency-run", "hyp:ledger-latency"


class _Heard:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, list[str], list[str]]] = []
        self.fails = False
        self.refuses = False  # the ClickHouse insert refuses, landing nothing
        self.inserted: list[dict[str, Any]] = []


@pytest.fixture
def heard(monkeypatch: pytest.MonkeyPatch) -> _Heard:
    """The hook, recording; every ClickHouse version insert lands at once."""
    w = _Heard()

    async def hook(
        org: str, namespace: str, keys: list[str], *, hypotheses: list[str], actor: str
    ) -> None:
        w.calls.append((namespace, actor, list(keys), list(hypotheses)))
        if w.fails:
            raise RuntimeError("ClickHouse is down")

    async def inserted(rows: list[dict[str, Any]], *, on_inserted: Any = None, **_k: Any) -> None:
        if w.refuses:
            raise pg_memory.AdmissionContendedError("the memory changed while it was read")
        w.inserted += rows
        if on_inserted is not None:
            on_inserted()

    monkeypatch.setattr(lifecycle, "_experiment_hook", hook)
    monkeypatch.setattr(lifecycle, "insert_memory_versions", inserted)
    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: False)
    return w


def _head(memory_type: str, key: str = EXP, *, namespace: str = "n", **cols: Any) -> Any:
    return memory_head(
        org="o",
        namespace=namespace,
        memory_key=key,
        memory_type=memory_type,
        actor="agent:a",
        **cols,
    )


def _over(head: Any, **overrides: Any) -> dict[str, Any]:
    """A version of `head` with `overrides`."""
    return memory_repo.build_memory_version_row(head, version=head.version + 1, **overrides)


def _insert(rows: list[dict[str, Any]], read: list[Any], **kw: Any) -> int:
    return asyncio.run(lifecycle.insert_versions_over_heads(rows, read, **kw))


def _set(rows: list[dict[str, Any]], heads: list[Any]) -> None:
    asyncio.run(kind_status.after_set(rows, heads))


def test_a_tombstone_of_an_experiment_calls_the_hook_once(heard: _Heard) -> None:
    live = _head("experiment", tags=["kind-status:done"])
    tombstone = _over(live, tombstoned_at=NOW)
    _insert([tombstone], [live])
    assert heard.inserted == [tombstone]
    assert heard.calls == [("n", "agent:a", [EXP], [])]


@pytest.mark.parametrize("status", ["superseded", "duplicate"])
def test_a_supersede_or_duplicate_of_an_experiment_calls_the_hook(
    heard: _Heard, status: str
) -> None:
    live = _head("experiment")
    _insert([_over(live, status=status)], [live])
    assert heard.calls == [("n", "agent:a", [EXP], [])]


def test_a_restore_of_an_experiment_calls_the_hook(heard: _Heard) -> None:
    deleted = _head("experiment", tombstoned_at=NOW)
    _insert([_over(deleted, tombstoned_at=None)], [deleted])
    assert heard.calls == [("n", "agent:a", [EXP], [])]


def test_a_status_write_on_a_hypothesis_calls_no_hook(heard: _Heard) -> None:
    live = _head("hypothesis", HYP, tags=["perf"])
    _insert([_over(live, tags=["perf", "kind-status:refuted", "kind-status-by:exp:a"])], [live])
    assert heard.calls == []


def test_a_planned_experiment_does_not_count_as_evidence() -> None:
    counts = lifecycle.counts_as_evidence
    assert not counts("experiment", "active", None, ["kind-status:planned"])
    assert counts("experiment", "active", None, ["kind-status:done"])
    assert counts("experiment", "active", None, [])
    # Only a live experiment row counts.
    assert not counts("experiment", "superseded", None, [])
    assert not counts("experiment", "active", NOW, [])
    assert not counts("semantic", "active", None, [])


def test_recording_a_planned_experiment_done_calls_after_experiments(heard: _Heard) -> None:
    planned = _head("experiment", tags=["kind-status:planned"])
    _set([_over(planned, tags=["kind-status:done"])], [planned])
    assert heard.calls == [("n", "agent:a", [EXP], [])]
    # Planned again: it stops counting.
    done = _head("experiment", tags=["kind-status:done"])
    _set([_over(done, tags=["kind-status:planned"])], [done])
    assert heard.calls[-1] == ("n", "agent:a", [EXP], [])


def test_retyping_a_fact_to_a_planned_experiment_calls_no_hook(heard: _Heard) -> None:
    fact = _head("semantic", tags=["perf"])
    _insert([_over(fact, memory_type="experiment", tags=["perf", "kind-status:planned"])], [fact])
    assert heard.calls == []


def test_setting_an_experiment_aside_calls_no_hook(heard: _Heard) -> None:
    live = _head("experiment", tags=["kind-status:done"])
    aside = ["kind-status:done", "set-aside:priority", "set-aside-on:2026-12-16"]
    _insert([_over(live, tags=aside)], [live])
    assert heard.calls == []


def test_a_failing_hook_leaves_the_write(heard: _Heard, caplog: pytest.LogCaptureFixture) -> None:
    heard.fails = True
    live = _head("experiment")
    tombstone = _over(live, tombstoned_at=NOW)
    _insert([tombstone], [live])
    assert heard.inserted == [tombstone]
    assert len(heard.calls) == 1
    assert "hypothesis status after a write in o/n failed" in caplog.text


def test_a_follow_up_that_fails_once_the_rows_are_in_still_hears_them(heard: _Heard) -> None:
    live = _head("experiment", tags=["kind-status:done"])
    tombstone = _over(live, tombstoned_at=NOW)

    async def then() -> int:
        raise RuntimeError("the vector copy failed")

    with pytest.raises(RuntimeError):
        _insert([tombstone], [live], then=then)
    assert heard.calls == [("n", "agent:a", [EXP], [])]
    # A refused insert lands nothing, so nothing is heard.
    heard.calls.clear()
    heard.refuses = True
    with pytest.raises(pg_memory.AdmissionContendedError):
        _insert([tombstone], [live], then=then)
    assert heard.calls == []


def test_under_postgres_a_failing_landed_still_hears_the_rows(
    heard: _Heard, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def commit(rows: list[dict[str, Any]], **_k: Any) -> Any:
        return SimpleNamespace(rows=rows)

    async def publish(_committed: Any) -> None:
        return None

    async def landed() -> None:
        raise RuntimeError("the outbox write failed")

    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle.pg_publish, "commit", commit)
    monkeypatch.setattr(lifecycle.pg_publish, "publish", publish)
    live = _head("experiment", tags=["kind-status:done"])
    with pytest.raises(RuntimeError):
        _insert([_over(live, tombstoned_at=NOW)], [live], landed=landed)
    assert heard.calls == [("n", "agent:a", [EXP], [])]


def test_importing_the_registry_registers_the_hook() -> None:
    code = (
        "import server.operations.registry\n"
        "from server.memory.app import kind_status\n"
        "from server.memory.store import lifecycle\n"
        "assert lifecycle._experiment_hook is kind_status._heard\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, check=True)


def test_the_hook_writes_as_the_requests_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    # A tombstone keeps its row's actor: that names the writer only where none writes.
    seen: list[str] = []

    async def after_experiments(
        org: str, ns: str, keys: Any, *, hypotheses: Any, actor: str
    ) -> list[Any]:
        seen.append(actor)
        return []

    monkeypatch.setattr(kind_status, "after_experiments", after_experiments)
    for principal, expected in (("user:maya", "user:maya"), ("", "agent:a")):
        monkeypatch.setattr(
            kind_status, "writer_actor", lambda fallback="", p=principal: p or fallback
        )
        asyncio.run(kind_status._heard("o", "n", [EXP], hypotheses=[], actor="agent:a"))
        assert seen[-1] == expected


def test_the_hook_prices_the_call_by_its_kinds_shape(heard: _Heard) -> None:
    from server.observability.budget_shape import current_budget_shape

    async def shape_after(rows: list[dict[str, Any]], read: list[Any]) -> str:
        await lifecycle.insert_versions_over_heads(rows, read)
        return current_budget_shape()

    live = _head("experiment", tags=["kind-status:done"])
    assert asyncio.run(shape_after([_over(live, tombstoned_at=NOW)], [live])) == "kinds"
    fact = _head("semantic", "fact:sla")
    assert asyncio.run(shape_after([_over(fact, tombstoned_at=NOW)], [fact])) == ""


def test_the_hook_reads_the_experiments_edges_sequentially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.ch import sequential_reads_active
    from server.memory.app import kind_records
    from server.memory.store import operator_edges

    reads: list[bool] = []

    async def kinds_open() -> bool:
        return True

    async def edge_rows_out(org: str, ns: str, keys: Any, *, relations: Any) -> list[Any]:
        reads.append(sequential_reads_active())
        return [{"to_key": HYP, "tombstoned_at": None}]

    async def recompute(org: str, ns: str, keys: Any, *, actor: str) -> list[Any]:
        return []

    monkeypatch.setattr(kind_records, "kinds_open", kinds_open)
    monkeypatch.setattr(operator_edges, "edge_rows_out", edge_rows_out)
    monkeypatch.setattr(kind_status, "recompute", recompute)
    asyncio.run(kind_status.after_experiments("o", "n", [EXP], actor="agent:a"))
    # An edge linked just before the experiment's write is not missed.
    assert reads == [True]


def test_memory_set_retyping_an_experiment_calls_after_experiments(heard: _Heard) -> None:
    live = _head("experiment")
    _set([_over(live, memory_type="semantic")], [live])
    # A new experiment row where an older one's edges outlived it counts again.
    _set([_over(live)], [None])
    assert heard.calls == [("n", "agent:a", [EXP], []), ("n", "agent:a", [EXP], [])]


def test_a_restored_hypothesis_reads_a_refutation_linked_while_it_was_deleted(
    heard: _Heard,
) -> None:
    deleted = _head("hypothesis", HYP, tombstoned_at=NOW, tags=["kind-status:open"])
    _insert([_over(deleted, tombstoned_at=None)], [deleted])
    assert heard.calls == [("n", "agent:a", [], [HYP])]


def test_a_rolled_back_hypothesis_reads_its_live_evidence(heard: _Heard) -> None:
    live = _head("hypothesis", HYP, tags=["kind-status:refuted", "kind-status-by:exp:a"])
    back = _over(live, tags=["kind-status:supported", "kind-status-by:exp:b"])
    _insert([back], [live])
    assert heard.calls == []
    _insert([back], [live], reinstates=True)
    assert heard.calls == [("n", "agent:a", [], [HYP])]


def test_adopting_a_fact_as_a_hypothesis_calls_no_hook(heard: _Heard) -> None:
    fact = _head("semantic", HYP)
    _insert([_over(fact, memory_type="hypothesis")], [fact])
    assert heard.calls == []


def test_retyping_a_fact_to_hypothesis_recomputes(heard: _Heard) -> None:
    fact = _head("semantic", HYP)
    _set([_over(fact, memory_type="hypothesis")], [fact])
    _set([_over(fact, memory_type="hypothesis")], [None])  # a first row
    assert heard.calls == [("n", "agent:a", [], [HYP])] * 2
    # Over a live hypothesis it keeps its tags.
    live = _head("hypothesis", HYP, tags=["kind-status:refuted"])
    _set([_over(live, value="The ledger read keeps p99 under 40 ms")], [live])
    assert len(heard.calls) == 2


def test_an_experiment_retyped_to_a_hypothesis_recomputes_both(heard: _Heard) -> None:
    # It stops counting, so its targets are set again, and the new hypothesis row holds the
    # experiment's status tags, so it is set too.
    live = _head("experiment", tags=["kind-status:done"])
    _set([_over(live, memory_type="hypothesis")], [live])
    assert heard.calls == [("n", "agent:a", [EXP], [EXP])]
    # A rollback that reinstates a hypothesis version over the experiment.
    _insert([_over(live, memory_type="hypothesis")], [live], reinstates=True)
    assert heard.calls[-1] == ("n", "agent:a", [EXP], [EXP])


@pytest.mark.parametrize("status", ["superseded", "proposed", "duplicate"])
def test_memory_set_over_a_retired_hypothesis_recomputes(heard: _Heard, status: str) -> None:
    retired = _head("hypothesis", HYP, status=status, tags=["kind-status:supported"])
    _set([_over(retired, status="active")], [retired])
    assert heard.calls == [("n", "agent:a", [], [HYP])]


def test_a_record_op_or_a_move_leaves_its_hypothesis_to_itself(heard: _Heard) -> None:
    fact = _head("semantic", HYP)
    planned = _head("experiment", tags=["kind-status:planned"])
    with kind_status.caller_sets_status():
        _set([_over(fact, memory_type="hypothesis")], [None])
        assert heard.calls == []
        # The experiments it makes start counting are still heard.
        _set([_over(planned, tags=["kind-status:done"])], [planned])
    assert heard.calls == [("n", "agent:a", [EXP], [])]
    _set([_over(fact, memory_type="hypothesis")], [None])
    assert heard.calls[-1] == ("n", "agent:a", [], [HYP])


def test_inside_a_callers_write_the_hooks_status_sets_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_kinds import StatusSet

    written = StatusSet(
        memory_key=HYP,
        memory_id="m-h",
        agent="a",
        user_id="-",
        session_id="-",
        status="refuted",
        status_by=EXP,
        status_on="2026-12-16",
    )

    async def after_experiments(
        org: str, ns: str, keys: Any, *, hypotheses: Any, actor: str
    ) -> list[StatusSet]:
        return [written]

    monkeypatch.setattr(kind_status, "after_experiments", after_experiments)

    def hear() -> None:
        asyncio.run(kind_status._heard("o", "n", [EXP], hypotheses=[], actor="agent:a"))

    hear()  # no caller answers it
    with kind_status.caller_sets_status() as kept:
        hear()
    # The record op answers it beside the statuses it sets itself.
    assert kept == [written]


def test_bulk_set_passes_new_hypothesis_rows_once_per_batch(heard: _Heard) -> None:
    rows, heads = [], []
    for i in range(3):
        fact = _head("semantic", f"hyp:{i}")
        rows.append(_over(fact, memory_type="hypothesis"))
        heads.append(None)
    exp = _head("experiment")
    rows.append(_over(exp, tombstoned_at=NOW))
    heads.append(exp)
    other = _head("semantic", "hyp:elsewhere", namespace="m")
    rows.append(_over(other, memory_type="hypothesis"))
    heads.append(None)
    _set(rows, heads)
    assert heard.calls == [
        ("n", "agent:a", [EXP], ["hyp:0", "hyp:1", "hyp:2"]),
        ("m", "agent:a", [], ["hyp:elsewhere"]),
    ]
    # A batch of no kind reads nothing.
    heard.calls.clear()
    _set([_over(_head("semantic", "k"))], [None])
    assert heard.calls == []


def _page() -> list[dict[str, Any]]:
    """A clear's page: a live, done experiment and a fact, as the FINAL projection reads."""
    cols = {"org": "o", "namespace": "n", "agent": "a", "actor": "agent:a", "version": 3}
    return [
        projection_row(memory_key=EXP, memory_type="experiment", tags=["kind-status:done"], **cols),
        projection_row(memory_key="fact:sla", memory_type="semantic", **cols),
    ]


def test_a_clear_hears_the_experiments_of_each_page_once(
    heard: _Heard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory.clear on ClickHouse: each tombstone that won is heard, once a page."""

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_k: Any) -> Any:
            return [] if params["after"] else _page()

    async def heads(keys: list[Any], **_k: Any) -> dict[Any, Any]:
        landed = {identity_key(r): r for r in heard.inserted}
        return {
            k: SimpleNamespace(version=r["version"], tombstoned_at=r["tombstoned_at"])
            for k, r in landed.items()
            if k in keys
        }

    async def reemitted(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(lifecycle, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(lifecycle, "reemit_embedding_rows_for_keys", reemitted)
    total, _ = asyncio.run(
        lifecycle._tombstone_ch_heads(
            "agent = 'a'", {"at": NOW, "clear_version": 10}, None, ch=_CH()
        )
    )
    assert total == 2
    assert heard.calls == [("n", "agent:a", [EXP], [])]


def test_a_clear_under_postgres_hears_each_committed_page(
    heard: _Heard, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def live_heads_in(*_a: Any, after: Any = None, **_k: Any) -> list[dict[str, Any]]:
        return [] if after else _page()

    async def commit(rows: list[dict[str, Any]], **_k: Any) -> Any:
        return SimpleNamespace(rows=rows)

    async def pending(_committed: Any) -> None:
        raise pg_lease.PublicationPending()

    async def retired(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(pg_memory, "live_heads_in", live_heads_in)
    monkeypatch.setattr(lifecycle.pg_publish, "commit", commit)
    monkeypatch.setattr(lifecycle.pg_publish, "publish", pending)
    monkeypatch.setattr(lifecycle, "retire_vectors_for_keys", retired)
    total, _, _ = asyncio.run(lifecycle._tombstone_heads("o", "n", None, "a", NOW, None, ch=None))
    assert total == 2
    assert heard.calls == [("n", "agent:a", [EXP], [])]


@pytest.mark.parametrize("op", ["memory.copy_to", "memory.cross_promote"])
def test_a_copy_is_heard_as_a_new_row(
    heard: _Heard, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A copied hypothesis holds the source namespace's status tags, and a copied
    experiment may meet evidence edges at its key: each is heard at its destination."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryCrossPromoteInput
    from server.memory.app import copy_ops
    from server.operations.base import Role

    sources = {
        HYP: _head("hypothesis", HYP, namespace="A", tags=["kind-status:refuted", f"{BY}x"]),
        EXP: _head("experiment", namespace="A", tags=["kind-status:done"]),
        "fact:sla": _head("semantic", "fact:sla", namespace="A"),
    }
    by_id = {str(h.memory_id): h for h in sources.values()}

    async def get_by_id(memory_id: str, **_k: Any) -> Any:
        return by_id.get(memory_id)

    async def get_by_key(identity: Any, key: str, **_k: Any) -> Any:
        return sources.get(key)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def plain(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "insert_memory_versions", nothing)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    monkeypatch.setattr("server.observability.audit.emit", nothing)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr("server.auth.authz.may_be_restricted", plain)
    auth = AuthInfo(
        subject="alice",
        org="o",
        namespaces=("A", "b"),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    set_current_auth(auth)
    try:
        for key, h in sources.items():
            if op == "memory.copy_to":
                body = {"from_org": "o", "from_namespace": "A", "to_namespace": "b"}
                copy = copy_ops.handle_memory_copy_to(MemoryCopyToInput(**body, memory_key=key))
            else:
                copy = copy_ops.handle_memory_cross_promote(
                    MemoryCrossPromoteInput(
                        from_org="o",
                        from_namespace="A",
                        from_memory_id=str(h.memory_id),
                        to_namespace="b",
                    )
                )
            asyncio.run(copy)
    finally:
        set_current_auth(None)
    assert [(ns, keys, hyps) for ns, _, keys, hyps in heard.calls] == [
        ("b", [], [HYP]),
        ("b", [EXP], []),
    ]


def test_a_snapshot_restore_hears_each_batch(
    heard: _Heard, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import snapshot_rows

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(snapshot_rows.settings, "ch_restore_batch_rows", 2)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_rows", nothing)
    monkeypatch.setattr(snapshot_rows.store, "insert_memory_versions", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    rows = [
        _over(_head("hypothesis", HYP, tags=["kind-status:supported", f"{BY}writer"])),
        _over(_head("semantic", "fact:sla")),
        _over(_head("experiment", tags=["kind-status:done"])),
    ]
    asyncio.run(snapshot_rows.insert_version_rows(rows, ch=None))
    assert heard.calls == [("n", "agent:a", [], [HYP]), ("n", "agent:a", [EXP], [])]


class _BulkCH:
    """No row at any key; every insert lands."""

    async def query_all(self, sql: str, params: Any = None, **_k: Any) -> list[dict[str, Any]]:
        return []

    async def query_one(self, sql: str, params: Any = None, **_k: Any) -> Any:
        return None

    async def insert(self, table: str, rows: list[dict[str, Any]], **_k: Any) -> None:
        return None


class _Embedder:
    model_name = "fake-test"
    dim = 3

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]


@pytest.mark.parametrize("follow_up_fails", [False, True])
def test_bulk_set_hears_its_batch_once(
    monkeypatch: pytest.MonkeyPatch, follow_up_fails: bool
) -> None:
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.app import bulk_set, session_summary
    from server.memory.app.extract import handler

    async def none(*_a: Any, **_k: Any) -> Any:
        return None

    async def empty(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    ch = _BulkCH()
    for module in (bulk_set, session_summary):
        monkeypatch.setattr(module, "get_client", lambda: ch)
        monkeypatch.setattr(module, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr("server.memory.store.versions_above", empty)
    monkeypatch.setattr("server.memory.app.blacklist_guard.find_match", none)
    monkeypatch.setattr("server.memory.app.blacklist_guard.note_hit", none)
    monkeypatch.setattr("server.memory.app.entity_resolution.resolve_entities_for_write", empty)
    monkeypatch.setattr("server.memory.store.insert_embedding_rows", none)
    monkeypatch.setattr("server.memory.store.usage.record_usage_event", none)
    for name in ("write_entity_vectors", "write_entity_edges", "write_entity_triples"):
        monkeypatch.setattr(bulk_set, name, none)
    heard: list[tuple[list[str], list[Any]]] = []

    async def after_set(rows: Any, heads: Any) -> None:
        heard.append(([r["memory_key"] for r in rows], list(heads)))

    async def follow_ups(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the graph write failed")

    monkeypatch.setattr(kind_status, "after_set", after_set)
    if follow_up_fails:
        monkeypatch.setattr(bulk_set, "_bulk_follow_ups", follow_ups)
    entries = [
        _BulkSetEntry(memory_key=f"note:{i}", memory_type="semantic", value=f"Deploys run {i}")
        for i in range(3)
    ]
    body = MemoryBulkSetInput(org="o", namespace="n", agent="a", entries=entries)
    if follow_up_fails:
        with pytest.raises(RuntimeError):
            asyncio.run(handler.handle_memory_bulk_set(body))
    else:
        assert len(asyncio.run(handler.handle_memory_bulk_set(body)).written) == 3
    # Once the rows are in, whether a follow-up failed or not: a retry finds them as heads.
    assert heard == [(["note:0", "note:1", "note:2"], [None, None, None])]


@pytest.mark.parametrize("landed", [False, True])
def test_memory_set_hears_its_row_once_it_landed(
    monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write

    planned = _head("experiment", tags=["kind-status:planned"])
    row = _over(planned, tags=["kind-status:done"])
    heard: list[tuple[list[Any], list[Any]]] = []

    async def resolve(inp: Any) -> tuple[Any, str, str]:
        return inp, "experiment", ""

    async def fetch(inp: Any) -> tuple[None, Any]:
        return None, planned

    async def expiry(*_a: Any, **_k: Any) -> None:
        return None

    async def review(w: Any, ch: Any) -> tuple[bool, dict[Any, Any]]:
        return False, {}

    async def decided(w: Any, *_a: Any, **_k: Any) -> Any:
        # The row lands, then a follow-up fails; or the write fails before it.
        w.memory_row, w.inserted = row, landed
        raise RuntimeError("the graph follow-up failed")

    async def after_set(rows: Any, heads: Any) -> None:
        heard.append((list(rows), list(heads)))

    monkeypatch.setattr(write, "get_client", lambda: None)
    monkeypatch.setattr(write, "_set_resolve_type", resolve)
    monkeypatch.setattr(write, "_set_fetch_existing", fetch)
    monkeypatch.setattr(write, "_guard_existing_row", lambda *_a: (False, None))
    monkeypatch.setattr(write, "_set_expiry", expiry)
    monkeypatch.setattr(write, "_review_outcome", review)
    monkeypatch.setattr(write, "_set_decided", decided)
    monkeypatch.setattr(write.pg, "enabled", lambda: False)
    monkeypatch.setattr(kind_status, "after_set", after_set)
    body = MemorySetInput(org="o", namespace="n", agent="a", memory_key=EXP, value="Ran it")
    with pytest.raises(RuntimeError):
        asyncio.run(write._memory_set_once(body))
    assert heard == ([([row], [planned])] if landed else [])


def test_a_copy_above_a_tombstone_is_heard_on_clickhouse(
    heard: _Heard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory.delete_version that lost a race writes the newer row back above its
    tombstone: the experiment counts again, as under Postgres."""
    from server.memory.app import handlers

    async def inserted(rows: list[dict[str, Any]], **_k: Any) -> None:
        heard.inserted += rows

    monkeypatch.setattr(handlers, "insert_memory_versions", inserted)
    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(handlers.pg, "enabled", lambda: False)
    live = _head("experiment", tags=["kind-status:done"])
    asyncio.run(handlers._write_above(live, tombstone=live.version + 1))
    assert [r["memory_key"] for r in heard.inserted] == [EXP]
    assert heard.calls == [("n", "agent:a", [EXP], [])]


class _Delete:
    def __init__(self) -> None:
        self.announces = False


@pytest.fixture
def delete(heard: _Heard, monkeypatch: pytest.MonkeyPatch) -> _Delete:
    """memory.delete over the hook: the tombstone lands and is heard."""
    from server.memory.app import handlers, webhooks

    w = _Delete()

    async def get_by_key(identity: Any, key: str, **_k: Any) -> Any:
        return _head("experiment" if key.startswith("exp:") else "semantic", key)

    async def retired(*_a: Any, **_k: Any) -> tuple[int, int]:
        return 0, 0

    async def announce(events: Any) -> bool:
        return w.announces

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(handlers, "_retire_derived", retired)
    monkeypatch.setattr(webhooks, "announce", announce)
    return w


def _delete_shape(*keys: str) -> str:
    """The shape one call noted last that deleted `keys` in turn, as memory.apply does."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app import handlers
    from server.observability.budget_shape import current_budget_shape

    async def run() -> str:
        for key in keys:
            await handlers.handle_memory_delete(
                MemoryDeleteInput(org="o", namespace="n", agent="-", memory_key=key)
            )
        return current_budget_shape()

    return asyncio.run(run())


def test_deleting_an_experiment_notes_the_kinds_shape(delete: _Delete) -> None:
    assert _delete_shape(EXP) == "kinds"
    assert _delete_shape("fact:sla") == ""


def test_an_experiment_delete_that_announces_notes_webhook_kinds_last(
    delete: _Delete,
) -> None:
    delete.announces = True
    assert _delete_shape(EXP) == "webhook_kinds"
    assert _delete_shape("fact:sla") == "webhook"
    # A later delete of the call that recomputes nothing keeps the recompute's price.
    assert _delete_shape(EXP, "fact:sla") == "webhook_kinds"


def _erasure_step(
    monkeypatch: pytest.MonkeyPatch, fails: dict[str, Exception]
) -> tuple[list[tuple[str, list[str], str]], Any]:
    """Run the erasure step over three namespaces of alice's experiments; each namespace
    in `fails` raises its error. The namespaces recomputed, and the step's answer or the
    error it raised."""
    from server.erasure.app import saga_steps

    recomputed: list[tuple[str, list[str], str]] = []

    async def keys_of_user(org: str, user_id: str) -> list[tuple[str, list[str]]]:
        assert (org, user_id) == ("o", "alice")
        return [("a", ["exp:1", "exp:2"]), ("b", ["exp:3"]), ("c", ["exp:4"])]

    async def after_experiments(org: str, ns: str, keys: list[str], *, actor: str) -> list[Any]:
        # Its status versions do not wait for the erasure the step runs in.
        assert refusals._own_erasure.get() == ("user_id", "alice")
        recomputed.append((ns, keys, actor))
        if ns in fails:
            raise fails[ns]
        return [object() for _ in keys]  # one status set a key

    monkeypatch.setattr(kind_status, "experiment_keys_of_user", keys_of_user)
    monkeypatch.setattr(kind_status, "after_experiments", after_experiments)
    try:
        return recomputed, asyncio.run(saga_steps._step_recompute_kinds_of_user("o", "alice"))
    except Exception as e:  # noqa: BLE001 — the test reads the error the step raised
        return recomputed, e


def test_the_erasure_step_recomputes_each_namespace_of_the_user(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.erasure.app import saga_steps

    recomputed, changed = _erasure_step(monkeypatch, {"b": RuntimeError("a bug")})
    # A failure no retry clears never stops the others, nor the erasure; the process
    # actor, never a token's.
    assert changed == 3
    actor = saga_steps._INDEX_RESET_ACTOR
    assert recomputed == [
        ("a", ["exp:1", "exp:2"], actor),
        ("b", ["exp:3"], actor),
        ("c", ["exp:4"], actor),
    ]
    assert "hypothesis status after erasing alice in o/b failed" in caplog.text


def test_the_erasure_step_waiting_for_another_erasure_runs_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another unfinished erasure that may reach a namespace's hypothesis rows refuses its
    status versions: every namespace still runs, then the step raises, so the saga runs
    it again and gives the attempt back; a store that is down is raised as it is."""
    from server.core.errors import BackendUnavailableError
    from server.erasure.app import saga
    from server.erasure.app.saga_steps import ErasureStepError

    waits = refusals.ErasureUnfinished("Memory intake waits for an unfinished erasure")
    recomputed, raised = _erasure_step(
        monkeypatch, {"a": waits, "b": BackendUnavailableError("ClickHouse is down")}
    )
    assert [ns for ns, _, _ in recomputed] == ["a", "b", "c"]
    assert isinstance(raised, kind_status.WaitsForErasure) and raised.__cause__ is waits
    assert saga._gives_back_attempt(ErasureStepError("kinds.recompute", raised))
    down = BackendUnavailableError("ClickHouse is down")
    _, raised = _erasure_step(monkeypatch, {"c": down})
    assert raised is down
    assert not saga._gives_back_attempt(ErasureStepError("kinds.recompute", raised))
