"""A namespace's document vector search method as its admin sets it
(`server/knowledge/app/vector_search_option.py`): what `knowledge.vector_search_set`
writes and refuses, and what `knowledge.vector_search_status` answers.

A defect these fail on: a `method` row that says `hnsw` written before its reset or
without one; a refused, repeated or dry-run call that writes a row; a refusal with
another sentence, or one that an unreadable fact lets through; `brute_force` refused; a
failed build that setting `hnsw` again does not start; a status whose `serving`
disagrees with what a search does; a method outside the closed set accepted; an index
that is served, or offered, while the deployment has it turned off; and a process that
keeps the state it held of an org after it changed a method there.
"""

from __future__ import annotations

import json
import math
import time
from typing import Any

import pydantic
import pytest

from server.core import naming
from server.core.errors import PreconditionFailedError
from server.core.schema import preflight
from server.core.vectors.index import build as index_build
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.api.models_vector_search import (
    VectorSearchSetInput,
    VectorSearchStatusInput,
)
from server.knowledge.app import (
    copy_freshness,
    knowledge_search,
    search,
    search_legs,
    vector_index_read,
)
from server.knowledge.app import vector_search_option as option
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_search_option as rules
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.settings import settings

ORG, NS, MODEL, WIDTH = "acme", "docs", "m", 3072
GIB = 1 << 30


class _Embedder:
    model_name = MODEL
    dim = WIDTH


class _World:
    """The facts the two ops read, and every state row they write, in order."""

    def __init__(self) -> None:
        self.row: dict[str, Any] = {"org": ORG, "namespace": NS}
        self.written: list[tuple[str, str, str, str]] = []  # namespace, slot, value, actor
        self.chunks = 300_000
        self.fleet = True
        self.version: str | Exception = "26.11.2.1"
        self.namespace_retention_days = 0
        self.org_rows: list[dict[str, Any]] | None = []
        self.other_graphs: int | Exception = 0
        self.cache: int | Exception = 5 * GIB
        self.parts = {"parts": 0, "n": 0, "estimate": 0, "graph_bytes": 0, "disk_bytes": 0}

    def indexed(self, build: str = vi.READY, *, age_s: float = 20, **detail: Any) -> vi.IndexState:
        """The namespace's method is `hnsw`, with a build row of the newest reset, the
        model and the width; the process's caches hold that state."""
        held = {"reset": 7, "model": MODEL, "width": WIDTH, "estimate": 2560, **detail}
        self.row.update(
            method=vi.HNSW,
            method_age_ms=3_600_000,
            reset=7,
            reset_pending=0,
            build=build,
            build_age_ms=int(age_s * 1000),
            build_detail=json.dumps(held),
        )
        state = vi.index_state(self.row)
        now = time.monotonic()
        index_state._cache[(DOCUMENT_INDEX, ORG)] = (
            math.inf,
            index_state._State([], frozenset({NS}), WIDTH),
        )
        index_state._fleet[DOCUMENT_INDEX] = (now, 10**12)
        index_state._verified[(DOCUMENT_INDEX, ORG)] = index_state.Verified(
            {NS: state}, 10**12, now
        )
        return state

    def slots(self, namespace: str = NS) -> list[tuple[str, str]]:
        return [(slot, value) for ns, slot, value, _ in self.written if ns == namespace]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def build_state(spec: vi.IndexSpec, org: str, namespace: str) -> vi.IndexState:
        return vi.index_state(w.row if namespace == NS else {"org": org, "namespace": namespace})

    async def write_method(
        spec: vi.IndexSpec, org: str, namespace: str, value: str, *, actor: str
    ) -> None:
        w.written.append((namespace, vi.METHOD, value, actor))
        if namespace == NS:
            w.row["method"] = value

    async def write_reset(
        spec: vi.IndexSpec, org: str, namespaces: Any, *, detail: str, actor: str, ch: Any
    ) -> None:
        for namespace in namespaces:
            w.written.append((namespace, vi.RESET, detail, actor))
            if namespace == NS:
                w.row["reset"] = int(w.row.get("reset") or 0) + 1

    async def value(of: Any) -> Any:
        if isinstance(of, Exception):
            raise of
        return of

    async def state_rows(
        spec: vi.IndexSpec, org: str, *, fresh: bool = False
    ) -> list[dict[str, Any]] | None:
        assert fresh, "the cap is checked against the rows as they are now"
        return w.org_rows

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == DOCUMENT_INDEX.migration
        return w.fleet

    async def retention_days(org: str, namespace: str) -> int:
        return w.namespace_retention_days

    async def declared_width(spec: vi.IndexSpec) -> int:
        return WIDTH

    monkeypatch.setattr(index_state, "build_state", build_state)
    monkeypatch.setattr(index_state, "write_method", write_method)
    monkeypatch.setattr(index_state, "write_reset", write_reset)
    monkeypatch.setattr(index_state, "declared_width", declared_width)
    monkeypatch.setattr(repo, "live_chunks", lambda *a, **k: value(w.chunks))
    monkeypatch.setattr(repo, "parts", lambda *a, **k: value(w.parts))
    monkeypatch.setattr(repo, "oldest_clickhouse_version", lambda: value(w.version))
    monkeypatch.setattr(index_state, "other_graph_bytes", lambda *a: value(w.other_graphs))
    monkeypatch.setattr(index_build, "index_cache_bytes", lambda: value(w.cache))
    monkeypatch.setattr(index_state, "state_rows", state_rows)
    monkeypatch.setattr(option, "fleet_at", fleet_at)
    monkeypatch.setattr(option, "namespace_retention_days", retention_days)
    monkeypatch.setattr(option, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(option, "get_client", lambda: object())
    monkeypatch.setattr(option, "writer_actor", lambda: "user:ada")
    vector_index_read.reset_skips()
    return w


async def _set(method: str = vi.HNSW, *, namespace: str = NS, dry_run: bool = False) -> Any:
    asked = VectorSearchSetInput(org=ORG, namespace=namespace, method=method, dry_run=dry_run)  # type: ignore[arg-type]
    return await option.handle_vector_search_set(asked)


async def _status() -> Any:
    return await option.handle_vector_search_status(VectorSearchStatusInput(org=ORG, namespace=NS))


async def _refused(world: _World, sentence: str, **asked: Any) -> None:
    """The call is refused with `sentence` and writes no row. A write through the
    same recorder then lands, so the empty record is not a recorder that sees nothing."""
    with pytest.raises(PreconditionFailedError) as refused:
        await _set(**asked)
    assert refused.value.message == sentence
    assert refused.value.extra["reason"] == "not_eligible"
    assert world.written == []
    await index_state.write_method(DOCUMENT_INDEX, ORG, "sentinel", vi.BRUTE_FORCE, actor="test")
    assert world.written == [("sentinel", vi.METHOD, vi.BRUTE_FORCE, "test")]


async def test_setting_hnsw_writes_the_method_and_a_reset(world: _World) -> None:
    """An eligible namespace: the reset is written first, then the method row, both by
    the caller, and the answer says the index is building."""
    answer = await _set()

    assert world.written == [
        (NS, vi.RESET, json.dumps({"reason": "set"}), "user:ada"),
        (NS, vi.METHOD, vi.HNSW, "user:ada"),
    ]
    assert (answer.changed, answer.method, answer.state) == (True, "hnsw", "building")
    assert answer.serving is False and answer.reason == "building"
    assert answer.detail == rules.DETAIL["building"]


async def test_a_set_drops_what_the_process_held_of_the_orgs_state(world: _World) -> None:
    """The process that changed a method reads the rows at its next write and search:
    its copy of that org's state is gone, another org's stays, and a call that writes
    nothing drops nothing."""
    world.indexed()
    other = index_state._State([], frozenset(), 0)
    index_state._cache[(DOCUMENT_INDEX, "other")] = (math.inf, other)
    try:
        await _set(dry_run=True)
        await _set()  # the method the namespace holds
        assert (DOCUMENT_INDEX, ORG) in index_state._cache and (
            DOCUMENT_INDEX,
            ORG,
        ) in index_state._verified

        await _set(vi.BRUTE_FORCE)

        assert (DOCUMENT_INDEX, ORG) not in index_state._cache
        assert (DOCUMENT_INDEX, ORG) not in index_state._verified
        assert index_state._cache[(DOCUMENT_INDEX, "other")] == (math.inf, other)
    finally:
        index_state.reset_cache()


async def test_a_live_process_below_the_migration_refuses_hnsw(world: _World) -> None:
    world.fleet = False  # also what an unread fleet answers
    await _refused(world, "Every server must run this release before an index can be built.")


async def test_a_clickhouse_replica_older_than_looms_floor_refuses_hnsw(world: _World) -> None:
    """The floor is the one a server refuses to start below: a replica below it joined
    after the start."""
    assert rules.CLICKHOUSE_FLOOR == preflight.MIN_VERSION
    world.version = "26.3.9.8"
    await _refused(
        world,
        "ClickHouse 26.3.9.8 is older than 26.4, the oldest release Loom runs on.",
    )


async def test_an_unreadable_clickhouse_version_refuses_hnsw(world: _World) -> None:
    world.version = RuntimeError("a replica did not answer")
    await _refused(world, "The version of every ClickHouse replica could not be read.")


async def test_an_access_mirror_refuses_hnsw(world: _World) -> None:
    mirror = naming.new_mirror_name()
    with pytest.raises(PreconditionFailedError) as refused:
        await _set(namespace=mirror)
    assert refused.value.message == rules.RESERVED
    assert "an access mirror or a code store" in rules.RESERVED and world.written == []
    await index_state.write_method(DOCUMENT_INDEX, ORG, "sentinel", vi.BRUTE_FORCE, actor="test")
    assert world.slots(mirror) == [] and world.slots("sentinel") == [(vi.METHOD, vi.BRUTE_FORCE)]


async def test_a_namespace_below_the_minimum_size_refuses_hnsw(world: _World) -> None:
    world.chunks = 41_200
    await _refused(world, "This namespace has 41,200 chunks. The index is offered from 200,000.")


@pytest.mark.parametrize("scope", ["deployment", "namespace"])
async def test_a_chunk_retention_refuses_hnsw(
    world: _World, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    if scope == "deployment":
        monkeypatch.setattr(settings, "retention_chunks_days", 30)
    else:
        world.namespace_retention_days = 30
    await _refused(
        world,
        "A chunk retention applies to this namespace. The index table has no expiry, so "
        "a vector would outlive its chunk.",
    )


async def test_an_org_at_its_cap_refuses_hnsw(world: _World) -> None:
    """The org's other namespaces whose method is `hnsw` count; this one and a
    namespace turned to brute force do not."""
    others = [f"n{i}" for i in range(3)]
    world.org_rows = [
        {"namespace": ns, "slot": vi.METHOD, "value": vi.HNSW} for ns in [*others, NS]
    ] + [{"namespace": "was", "slot": vi.METHOD, "value": vi.BRUTE_FORCE}]
    assert (await _set(dry_run=True)).eligible is True  # three others, and a cap of four

    world.org_rows.append({"namespace": "n3", "slot": vi.METHOD, "value": vi.HNSW})
    await _refused(
        world,
        "This organization already has 4 namespaces with an HNSW index, the most it may have.",
    )


async def test_an_unreadable_org_state_refuses_hnsw(world: _World) -> None:
    world.org_rows = None
    await _refused(world, "The organization's indexed namespaces could not be read.")


async def test_a_graph_that_does_not_fit_the_index_cache_refuses_hnsw(world: _World) -> None:
    """300,000 chunks of 3,072 dimensions load about 188.5 MiB of graph: refused when the
    other indexes leave less than that of 80% of the cache, with this namespace's
    figure alone in the sentence."""
    need = reference.estimate(chunks=300_000, dims=WIDTH, quantization="b1").memory_bytes
    world.other_graphs = int(0.8 * 5 * GIB) - need
    assert (await _set(dry_run=True)).eligible is True  # it fits to the byte

    world.other_graphs += 1
    sentence = (
        f"This index needs about {rules.size(need)} of ClickHouse index cache, more than is free."
    )
    await _refused(world, sentence)
    assert rules.size(need) == "188.5 MiB" and str(world.other_graphs) not in sentence


@pytest.mark.parametrize("unread", ["cache", "other_graphs", "no_cache"])
async def test_an_unreadable_index_cache_refuses_hnsw(world: _World, unread: str) -> None:
    if unread == "cache":
        world.cache = RuntimeError("no such setting")
    elif unread == "no_cache":
        world.cache = 0
    else:
        world.other_graphs = RuntimeError("timeout")
    await _refused(world, "The size of ClickHouse's vector index cache could not be read.")


async def test_a_dry_run_writes_nothing_and_returns_the_estimate_and_the_refusal(
    world: _World,
) -> None:
    world.chunks = 41_200
    answer = await _set(dry_run=True)

    assert (answer.changed, answer.method, answer.state) == (False, "brute_force", "off")
    assert answer.eligible is False
    assert answer.refusal == "This namespace has 41,200 chunks. The index is offered from 200,000."
    cost = reference.estimate(chunks=41_200, dims=WIDTH, quantization="b1")
    assert answer.estimate.model_dump() == cost._asdict() and cost.storage_bytes > 0
    assert answer.reference is None
    # An eligible dry run changes nothing either.
    world.chunks = 300_000
    assert (await _set(dry_run=True)).eligible is True
    assert world.written == []
    await index_state.write_method(DOCUMENT_INDEX, ORG, "sentinel", vi.BRUTE_FORCE, actor="test")
    assert len(world.written) == 1


async def test_setting_the_held_method_writes_nothing(world: _World) -> None:
    """`brute_force` on a namespace that never set the method, and `hnsw` on one whose
    index is ready or building."""
    assert (await _set(vi.BRUTE_FORCE)).changed is False
    world.indexed(vi.READY)
    assert (await _set(vi.HNSW)).changed is False
    world.indexed(vi.BUILDING, phase=vi.PHASE_FILL)
    assert (await _set(vi.HNSW)).changed is False
    assert world.written == []
    await index_state.write_method(DOCUMENT_INDEX, ORG, "sentinel", vi.BRUTE_FORCE, actor="test")
    assert len(world.written) == 1


async def test_hnsw_on_a_failed_build_writes_a_reset(world: _World) -> None:
    """The reset alone: the method row already says `hnsw`. The failed row then names
    an older reset, so the answer says the index is building."""
    world.indexed(vi.FAILED, reason=vi.RECALL_CHECK_FAILED, checked_recall=0.91)
    before = await _status()
    assert (before.state, before.reason) == ("failed", "recall_check_failed")
    assert before.checked_recall == 0.91 and before.detail == rules.DETAIL["recall_check_failed"]

    answer = await _set(vi.HNSW)

    assert world.written == [(NS, vi.RESET, json.dumps({"reason": "set"}), "user:ada")]
    assert (answer.changed, answer.state, answer.reason) == (True, "building", "building")


async def test_a_failed_build_of_another_model_stays_failed_and_starts_again(
    world: _World,
) -> None:
    """The index build leaves a failed row as it is whatever model it names, so the
    status says `failed` and a set to `hnsw` writes the reset."""
    world.indexed(vi.FAILED, model="another", reason=vi.RECALL_CHECK_FAILED)
    before = await _status()
    assert (before.state, before.reason) == ("failed", "recall_check_failed")

    answer = await _set(vi.HNSW)

    assert world.written == [(NS, vi.RESET, json.dumps({"reason": "set"}), "user:ada")]
    assert (answer.changed, answer.state) == (True, "building")


async def test_brute_force_is_never_refused(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every fact that refuses `hnsw` holds, and the method row is written alone."""
    world.indexed(vi.READY)
    world.fleet, world.version, world.chunks = False, RuntimeError("down"), 0
    world.org_rows, world.cache, world.namespace_retention_days = None, 0, 30
    monkeypatch.setattr(settings, "knowledge_vector_index_max_namespaces_per_org", 0)

    answer = await _set(vi.BRUTE_FORCE)

    assert world.written == [(NS, vi.METHOD, vi.BRUTE_FORCE, "user:ada")]
    assert (answer.changed, answer.method, answer.state) == (True, "brute_force", "off")
    assert (answer.serving, answer.reason, answer.eligible) == (False, "", False)


def _default_search() -> search.HybridSearchQuery:
    """The vector leg of a search that sets no field but its query."""
    return search.HybridSearchQuery(
        org=ORG,
        namespaces=(NS,),
        embedding_model=MODEL,
        query_vec=[0.0] * WIDTH,
        top_k=knowledge_search.default_vector_leg_rows(ORG, NS),
    )


@pytest.mark.parametrize(("reranker", "rows"), [("", 45), ("builtin:openai", 90)])
async def test_the_status_plans_for_the_rows_a_default_search_asks_its_vector_leg_for(
    monkeypatch: pytest.MonkeyPatch, reranker: str, rows: int
) -> None:
    """A search that sets no field but its query is hybrid and collapses sections: it
    asks its vector leg for nine times its page, or three times the head the
    deployment's reranker takes, and the status asks the plan for as many."""
    legs: list[int] = []

    async def vector_leg(q: search.HybridSearchQuery) -> list[search.ChunkHit]:
        legs.append(q.top_k)
        return []

    async def no_hits(q: search.HybridSearchQuery) -> list[search.ChunkHit]:
        return []

    async def stats(*a: Any, **k: Any) -> tuple[float, dict[str, float]]:
        return 1.0, {}

    monkeypatch.setattr(search, "hybrid_search", vector_leg)
    monkeypatch.setattr(search, "lexical_search", no_hits)
    monkeypatch.setattr(search, "keys_search", no_hits)
    monkeypatch.setattr(search_legs.knowledge_bm25, "lexical_stats", stats)
    monkeypatch.setattr(search_legs.ch, "get_client", lambda: object())
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", reranker)
    asked = KnowledgeSearchInput(org=ORG, namespace=NS, query="how the index is built")
    pool = knowledge_search._rerank_pool(knowledge_search._rerank_endpoint(asked))
    run = knowledge_search._namespaces_search(
        asked,
        _Embedder(),  # type: ignore[arg-type]
        [0.0] * WIDTH,
        pool,
        knowledge_search._Dropped(),
    )

    await run([NS])

    assert legs == [rows]
    assert _default_search().top_k == rows


@pytest.mark.parametrize(
    ("build", "over", "reason"),
    [
        (vi.READY, {}, ""),
        (vi.READY, {"age_s": 601}, "unverified"),
        (vi.READY, {"estimate": vi.RESCORING_BOUND_ROWS}, "merging"),
        (vi.READY, {"estimate": 20_000}, "merging"),
        (vi.READY, {"model": "another"}, "building"),
        (vi.BUILDING, {"phase": vi.PHASE_FILL}, "building"),
        (vi.FAILED, {"reason": vi.CACHE_TOO_SMALL}, "cache_too_small"),
    ],
)
async def test_status_serving_is_the_read_paths_test(
    world: _World, build: str, over: dict[str, Any], reason: str
) -> None:
    """`serving` is what the search's own plan decides for a search that sets only its
    query, and the reason is that plan's, in the status's words. An estimate of 20,000
    rows is under the bound for 160 candidates and over it for the 360 that search
    asks for."""
    world.indexed(build, **over)
    plan = await vector_index_read.plan(_default_search(), object())

    answer = await _status()

    assert answer.serving is (NS in plan.indexed)
    assert answer.serving is (reason == "") and answer.reason == reason
    assert answer.detail == rules.DETAIL.get(reason, "")
    # A ready row a search does not read as the index of its model is not `ready`.
    assert answer.state == (vi.BUILDING if reason == "building" else build)
    assert (answer.method, answer.embedding_dim) == ("hnsw", WIDTH)


@pytest.mark.parametrize(("reranker", "rows"), [("", 45), ("builtin:openai", 90)])
async def test_status_asks_the_plan_a_search_runs(
    world: _World, monkeypatch: pytest.MonkeyPatch, reranker: str, rows: int
) -> None:
    """A ready index the plan would not read is not reported as serving, and the plan
    is asked for the rows of the reranker in force."""
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", reranker)
    world.indexed(vi.READY)
    asked: list[search.HybridSearchQuery] = []

    async def plan(q: search.HybridSearchQuery, ch: Any) -> vector_index_read.Plan:
        asked.append(q)
        return vector_index_read.Plan((), {NS: vi.SKIP_FAILED})

    monkeypatch.setattr(vector_index_read, "plan", plan)

    answer = await _status()

    assert (answer.serving, answer.reason, answer.state) == (False, "unverified", "ready")
    assert asked == [_default_search()]
    assert asked[0].top_k == rows
    assert not search.filtered(asked[0]) and not asked[0].brute_force


@pytest.mark.parametrize(
    ("head", "build", "state", "reason"),
    [
        (41, vi.READY, "ready", ""),
        (42, vi.READY, "ready", "page_size"),
        (42, vi.BUILDING, "building", "page_size"),
        (42, vi.FAILED, "failed", "building"),
    ],
)
async def test_a_reranker_head_too_large_for_the_index_is_the_status_reason(
    world: _World, monkeypatch: pytest.MonkeyPatch, head: int, build: str, state: str, reason: str
) -> None:
    """A deployment reranker whose head is 42 or more makes a search that sets only
    its query ask for over 1,000 candidates, which no index read serves: the status
    answers the word that search is skipped with, whatever the build holds, except a
    failed build, whose own reason comes first."""
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "builtin:openai")
    monkeypatch.setattr(settings, "knowledge_search_rerank_top", head)
    world.indexed(build)
    plan = await vector_index_read.plan(_default_search(), object())

    answer = await _status()

    assert (answer.state, answer.serving, answer.reason) == (state, not reason, reason)
    assert answer.detail == rules.DETAIL.get(reason, "")
    if head == 42:
        assert plan.skipped == {NS: vi.SKIP_PAGE_SIZE}


@pytest.mark.parametrize(
    ("held", "build", "state", "reason"),
    [
        (copy_freshness.Withheld(unread=frozenset({NS})), vi.READY, "ready", "filtered"),
        (copy_freshness.Withheld(pairs=frozenset({(NS, "s1")})), vi.READY, "ready", "filtered"),
        (copy_freshness.Withheld(pairs=frozenset({("other", "s1")})), vi.READY, "ready", ""),
        (copy_freshness.Withheld(unread=frozenset({NS})), vi.BUILDING, "building", "building"),
    ],
)
async def test_a_withheld_source_is_the_status_reason_of_a_ready_index(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    held: copy_freshness.Withheld,
    build: str,
    state: str,
    reason: str,
) -> None:
    """A namespace with a source past the withhold bound, or whose stamps could not be
    read, is scanned by a search that sets only its query, and skipped with
    `filtered`: the status of its ready index answers that word and its sentence. An
    index that is not ready keeps its own reason, and another namespace's source
    changes nothing."""
    world.indexed(build)
    client = object()
    monkeypatch.setattr(option, "get_client", lambda: client)
    read: list[Any] = []

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        read.append((org, tuple(namespaces), ch))
        return held

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    plan = await vector_index_read.plan(_default_search(), client)

    answer = await _status()

    assert (answer.state, answer.serving, answer.reason) == (state, not reason, reason)
    assert answer.detail == rules.DETAIL.get(reason, "")
    assert plan.skipped == ({NS: reason} if reason else {})
    # The status reads the sources through the handler's client, as the search does.
    assert read == [(ORG, (NS,), client)] * 2


async def test_an_index_of_another_width_than_the_embedders_is_not_serving(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search's query vector has the serving embedder's width, so an index that is
    ready at the width the table declares, and not at the embedder's, serves nothing:
    the status asks the plan at the embedder's width and says so."""
    world.indexed(vi.READY)
    assert (await _status()).serving is True

    class Narrow(_Embedder):
        dim = WIDTH // 3

    monkeypatch.setattr(option, "get_embedder", lambda: Narrow())
    vector_index_read.reset_skips()

    answer = await _status()

    assert (answer.serving, answer.state, answer.reason) == (False, "building", "building")
    assert answer.detail == rules.DETAIL["building"] and answer.verified_at is None


@pytest.mark.parametrize(
    ("change", "fleet_ready", "reason"),
    [
        ({"reset_pending": 1}, True, "erasure"),
        ({}, False, "fleet_upgrading"),
        ({"build_age_ms": 500_000}, True, "fleet_upgrading"),  # stamped before the beat
        (
            {"build": vi.FAILED, "build_detail": '{"reset": 7, "reason": "recall_check_failed"}'},
            True,
            "recall_check_failed",
        ),
    ],
)
def test_the_reason_names_what_keeps_an_index_from_serving(
    world: _World, change: dict[str, Any], fleet_ready: bool, reason: str
) -> None:
    world.indexed(vi.READY)
    index = vi.index_state({**world.row, **change})
    said = rules.not_serving(
        index, vi.SKIP_UNVERIFIED, disabled=False, fleet_ready=fleet_ready, below_age_ms=400_000
    )
    assert said == reason and rules.DETAIL[said]
    assert rules.not_serving(index, "", disabled=False, fleet_ready=True, below_age_ms=None) == ""


def test_an_unknown_method_is_refused_as_invalid() -> None:
    """The set is closed: `ivf` is no method, nor is any other word."""
    for word in ("ivf", "exact", "HNSW", ""):
        with pytest.raises(pydantic.ValidationError):
            VectorSearchSetInput(org=ORG, namespace=NS, method=word)  # type: ignore[arg-type]
    assert VectorSearchSetInput(org=ORG, namespace=NS, method="hnsw").dry_run is False


async def test_the_cap_at_zero_refuses_and_reports_disabled(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the cap at 0 `hnsw` is refused, a ready index is not served and its status
    says so, and no writer and no search finds an indexed namespace."""
    monkeypatch.setattr(settings, "knowledge_vector_index_max_namespaces_per_org", 0)
    await _refused(world, "The HNSW index is turned off for this deployment.")
    world.written.clear()

    world.indexed(vi.READY)
    answer = await _status()

    assert (answer.method, answer.state, answer.serving) == ("hnsw", "off", False)
    assert (answer.reason, answer.detail) == ("disabled", rules.DISABLED)
    assert (answer.eligible, answer.refusal) == (False, rules.DISABLED)
    assert await index_state.indexed_namespaces(DOCUMENT_INDEX, ORG) == frozenset()
    assert await index_state.index_width(DOCUMENT_INDEX, ORG) == 0
    assert await vector_index_read.plan(_default_search(), object()) == vector_index_read.Plan(
        (), {}
    )
    # At any other cap the same state is served.
    monkeypatch.setattr(settings, "knowledge_vector_index_max_namespaces_per_org", 1)
    assert (await _status()).serving is True
    assert await index_state.indexed_namespaces(DOCUMENT_INDEX, ORG) == frozenset({NS})


async def test_a_namespace_that_never_set_the_method_reads_as_brute_force(world: _World) -> None:
    answer = await _status()

    assert (answer.method, answer.state, answer.serving) == ("brute_force", "off", False)
    assert (answer.reason, answer.detail) == ("", "")
    assert (answer.embedding_model, answer.embedding_dim, answer.chunks_live) == (
        MODEL,
        WIDTH,
        300_000,
    )
    assert (answer.eligible, answer.refusal, answer.reference) == (True, "", None)
    assert answer.estimate.storage_bytes > answer.estimate.memory_bytes > 0
    assert answer.estimate.build_seconds > 0


async def test_the_status_of_an_index_holds_what_the_build_and_the_parts_say(
    world: _World,
) -> None:
    from datetime import UTC, datetime

    world.indexed(vi.READY, dead=30, checked_recall=0.99, ready_at="2031-03-04 05:06:07.089")
    world.row["build_written_at"] = datetime(2031, 3, 4, 6, 0, 0)
    world.parts = {"parts": 3, "n": 300, "estimate": 9, "graph_bytes": 1234, "disk_bytes": 5678}

    answer = await _status()

    assert (answer.chunks_indexed, answer.parts, answer.dead_share) == (300, 3, 0.1)
    assert (answer.index_bytes, answer.memory_bytes) == (5678, 1234)
    assert answer.checked_recall == 0.99
    assert answer.built_at == datetime(2031, 3, 4, 5, 6, 7, 89000, tzinfo=UTC)
    assert answer.verified_at == datetime(2031, 3, 4, 6, 0, 0, tzinfo=UTC)
