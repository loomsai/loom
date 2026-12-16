"""`_embed_batch`: batch the happy path, isolate failures per row; `_embed_rows`: up to
`embedding_worker_concurrency` calls at once, none started past half the pass's deadline.

This worker's value is its per-row failure accounting — attempts bumped, poison
detected, a retry stub re-inserted carrying that row's own error. `embed_many`
raises for the whole batch: a naive swap would fail every row for one bad input
and lose every individual error. A failed batch is halved down to small parts whose
texts are embedded one at a time. These tests pin the behaviour that makes batching
safe.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.llm import customer
from server.memory.workers import embedding as w
from server.memory.workers.embedding import EmbeddingWorkerConfig
from server.observability import genai
from server.settings import settings
from server.workers import registry
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.test_embedding_worker_fence import _stub, worker_env  # noqa: F401


class _Embedder:
    """Records every `embed_many` call, so batching and per-row isolation are
    observable. `embed` is the query path; a stored vector must never use it."""

    model_name = "fake-test"
    dim = 3

    def __init__(
        self,
        *,
        many_raises: bool = False,
        many_returns: int | None = None,
        fail_texts: tuple[str, ...] = (),
    ) -> None:
        self.calls: list[list[str]] = []
        self._many_raises = many_raises
        self._many_returns = many_returns
        self._fail_texts = fail_texts

    async def embed(self, text: str) -> list[float]:
        raise AssertionError("a stored vector came from the query path")

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if len(texts) > 1 and self._many_raises:
            raise RuntimeError("provider 500 on the whole batch")
        if any(t in self._fail_texts for t in texts):
            raise RuntimeError(f"boom on {texts}")
        n = self._many_returns if len(texts) > 1 and self._many_returns is not None else len(texts)
        return [[1.0, 2.0, 3.0] for _ in range(n)]


async def _embed_batch(e: Any, texts: list[str]) -> list[tuple[list[float] | None, str]]:
    out: list[tuple[list[float] | None, str]] = []
    await w._embed_batch(e, texts, out)
    return out


@pytest.mark.asyncio
async def test_happy_path_makes_one_batched_call() -> None:
    """One call per batch, not one per row: one call per row costs ~240 ms each."""
    e = _Embedder()
    out = await _embed_batch(e, [f"t{i}" for i in range(100)])
    assert len(e.calls) == 1 and len(e.calls[0]) == 100
    assert len(out) == 100
    assert all(v is not None and err == "" for v, err in out)


@pytest.mark.asyncio
async def test_batch_failure_isolates_the_bad_row() -> None:
    """One poison input must not fail its neighbours, and the failure keeps
    its own message (what the attempts/poison accounting writes into
    `embed_last_error`)."""
    e = _Embedder(many_raises=True, fail_texts=("bad",))
    out = await _embed_batch(e, ["ok1", "bad", "ok2"])
    assert e.calls == [["ok1", "bad", "ok2"], ["ok1"], ["bad"], ["ok2"]]
    assert out[0][0] is not None and out[0][1] == ""
    assert out[1][0] is None and "boom on" in out[1][1]
    assert out[2][0] is not None and out[2][1] == ""


@pytest.mark.asyncio
async def test_length_mismatch_is_refused_not_zipped() -> None:
    """A short batch zipped onto the rows would attach one memory's vector to
    another with no error anywhere; a mismatch falls back to per-row embeds."""
    e = _Embedder(many_returns=2)
    out = await _embed_batch(e, ["a", "b", "c"])
    assert e.calls == [["a", "b", "c"], ["a"], ["b"], ["c"]]
    assert len(out) == 3
    assert all(v is not None for v, _ in out)


@pytest.mark.asyncio
async def test_one_bad_input_among_thousands_is_found_in_a_few_calls() -> None:
    """A pass of thousands of texts cannot send one call per text when one of them
    fails: that is minutes of calls and the pass would hit its deadline every time,
    so the bad row would never be counted. Halving down to parts of 100 finds it in
    under 100 calls."""
    texts = [f"t{i}" for i in range(4096)]
    e = _Embedder(fail_texts=("t1234",))
    out = await _embed_batch(e, texts)
    assert len(e.calls) < 100
    assert out[1234][0] is None and "boom on" in out[1234][1]
    assert all(v is not None and err == "" for i, (v, err) in enumerate(out) if i != 1234)


@pytest.mark.asyncio
async def test_a_batch_where_every_text_fails_costs_about_one_call_per_text() -> None:
    """Every text failing (a key the provider answers 403 for each) takes about one
    call per text, as embedding each alone does; halving all the way down would take
    twice that."""
    e = _Embedder(fail_texts=tuple(f"t{i}" for i in range(4000)))
    out = await _embed_batch(e, [f"t{i}" for i in range(4000)])
    assert len(e.calls) <= 4000 * 1.05
    assert all(v is None and "boom on" in err for v, err in out)


@pytest.mark.asyncio
async def test_single_row_is_a_batch_of_one_over_the_raw_text() -> None:
    """The most common recovery (one memory whose inline embed failed) stores
    the raw text's vector, as memory.set does; `embed` would normalise it."""
    e = _Embedder()
    out = await _embed_batch(e, ["only  one\n"])
    assert e.calls == [["only  one\n"]]
    assert out[0][0] is not None


@pytest.mark.asyncio
async def test_empty_input_makes_no_calls() -> None:
    e = _Embedder()
    assert await _embed_batch(e, []) == []
    assert e.calls == []


@pytest.mark.asyncio
async def test_result_order_matches_input_order() -> None:
    """Callers `zip(rows, results, strict=True)`, so order is load-bearing."""
    e = _Embedder(many_raises=True, fail_texts=("b", "d"))
    out = await _embed_batch(e, ["a", "b", "c", "d"])
    assert [v is None for v, _ in out] == [False, True, False, True]


def test_reconciliation_stub_carries_the_embedder_model() -> None:
    """The stub's `embedding_model` must match what the embed will write.

    `memory_embeddings` is ReplacingMergeTree ORDER BY
    (org, namespace, agent, user_id, session_id, scope, embedding_model, memory_key)
    — `embedding_model` is part of the DEDUP KEY. A reconciliation stub written with
    a different model than the embed produces is a different row, so the embedded row
    never replaces it, the `embedding_dim = 0` row survives forever, and
    `find_embedding_stubs` re-picks it on every pass.

    A stub with `embedding_model=""` would loop exactly that way, re-embedding
    the same memories on every pass until the orphan rows are deleted. Matching
    the model is what makes convergence structural rather than accidental.

    Asserted structurally because the loop only manifests against a real
    ReplacingMergeTree over several passes — no unit test can observe it, but this
    catches the one-token mistake that causes it.
    """
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[2] / "server" / "memory" / "workers" / "embedding.py"
    ).read_text()
    assert "await _queue_orphans(cfg, embedder.model_name" in src, "reconciliation is missing"
    body = src.split("async def _queue_orphans(", 1)[1].split("\nasync def ", 1)[0]
    queues = body.split("queue_heads_for_embedding(")[1:]
    assert queues, "the reconciliation queues no stub"
    for call in queues:
        assert call.split(")", 1)[0].endswith("embedding_model=model"), (
            "the reconciliation stub must carry the embedder's model name; an empty or "
            "mismatched model makes the row unreplaceable and re-embedded forever"
        )
    assert 'embedding_model=""' not in body


def test_embedder_is_available_before_reconciliation() -> None:
    """Ordering matters: the stub needs the model name before it is built.

    `embedder = get_embedder()` must be bound before the stub drain: if
    reconciliation defaulted the model to "" instead, it would lint clean and
    loop forever.
    """
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[2] / "server" / "memory" / "workers" / "embedding.py"
    ).read_text()
    run_pass = src.split("async def run_pass", 1)[1]
    assert run_pass.index("embedder = get_embedder()") < run_pass.index(
        "await _reconcile(cfg, embedder"
    ), "the embedder must be acquired before the reconciliation block uses it"


@pytest.mark.asyncio
async def test_each_pass_reads_the_batch_size_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The supervisor's pass takes `embedding_worker_batch_size` stubs, read at each pass,
    so an override reaches the next pass; a config built with filters alone takes it too,
    and an explicit `batch_size` still wins."""
    from server.core import org_registry
    from server.memory import store as memory_repo

    seen: list[tuple[str, int]] = []

    async def reconcile(cfg: Any, *_: Any) -> None:
        seen.append(("orphans", cfg.batch_size))

    async def find_stubs(**kw: Any) -> list[dict[str, Any]]:
        seen.append(("stubs", kw["batch_size"]))
        return []

    async def nothing_refused() -> list[str]:
        return []

    async def none_off() -> set[str]:
        return set()

    monkeypatch.setattr(w, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(w, "_reconcile", reconcile)
    monkeypatch.setattr(org_registry, "work_refused", nothing_refused)
    monkeypatch.setattr(customer, "switched_off_orgs", none_off)
    monkeypatch.setattr(memory_repo, "find_embedding_stubs", find_stubs)

    monkeypatch.setattr(settings, "embedding_worker_batch_size", 7)
    await w.run_pass()
    monkeypatch.setattr(settings, "embedding_worker_batch_size", 4000)
    await w.run_pass()
    assert w.EmbeddingWorkerConfig(namespace_filter="n").batch_size == 4000
    await w.run_pass(w.EmbeddingWorkerConfig(batch_size=10))
    assert seen == [
        ("orphans", 7),
        ("stubs", 7),
        ("orphans", 4000),
        ("stubs", 4000),
        ("orphans", 10),
        ("stubs", 10),
    ]


class _Lanes:
    """Records each call's size and the most calls in flight at once; a call for an org
    in `hangs` never answers."""

    model_name, dim = "fake-test", 3

    def __init__(self, hangs: tuple[str, ...] = (), on_call: Any = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self.in_flight = 0
        self.most_in_flight = 0
        self.hangs = hangs
        self.on_call = on_call

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        org = customer.current()
        self.calls.append((org, len(texts)))
        if self.on_call:
            self.on_call()
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            for _ in range(3):
                await asyncio.sleep(0)
            if org in self.hangs:
                await asyncio.Event().wait()
        finally:
            self.in_flight -= 1
        return [[1.0, 2.0, 3.0] for _ in texts]


@pytest.fixture
def unmetered(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "inference_customer_header", "")
    genai._identity.set(None)
    yield
    genai._identity.set(None)


def _rows(orgs: int, each: int) -> list[dict[str, Any]]:
    return [
        {"org": f"o{o}", "content_excerpt": f"m{o}-{i}"} for o in range(orgs) for i in range(each)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 4])
async def test_the_calls_of_many_orgs_run_up_to_the_concurrency_setting_at_once(
    monkeypatch: pytest.MonkeyPatch, unmetered: None, concurrency: int
) -> None:
    """A call names one org, so a pass over 400 orgs makes 400 calls: one after another,
    they outlast the pass's deadline at the provider's round trip."""
    monkeypatch.setattr(settings, "embedding_worker_concurrency", concurrency)
    emb = _Lanes()
    out = await w._embed_rows(emb, _rows(400, 10))
    assert sorted(emb.calls) == sorted((f"o{o}", 10) for o in range(400))
    assert emb.most_in_flight == concurrency
    assert all(v is not None and err == "" for v, err in out)


@pytest.mark.asyncio
async def test_one_orgs_backlog_is_cut_into_a_part_for_each_call(
    monkeypatch: pytest.MonkeyPatch, unmetered: None
) -> None:
    monkeypatch.setattr(settings, "embedding_worker_concurrency", 4)
    emb = _Lanes()
    out = await w._embed_rows(emb, _rows(1, 4000))
    assert emb.calls == [("o0", 1000)] * 4
    assert emb.most_in_flight == 4
    assert all(v is not None for v, _ in out)


@pytest.mark.asyncio
async def test_no_call_starts_in_the_second_half_of_the_passs_deadline(
    monkeypatch: pytest.MonkeyPatch, unmetered: None
) -> None:
    """The rows no call took come back held with no retry time: the pass writes nothing
    for them and spends none of their attempts, and the next pass takes them."""
    now = [0.0]

    def slow() -> None:
        now[0] += 30.0

    monkeypatch.setattr(w, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: 100.0)
    rows = _rows(5, 1)
    emb = _Lanes(on_call=slow)
    out = await w._embed_rows(emb, rows)
    assert emb.calls == [("o0", 1), ("o1", 1)]
    assert [v is not None for v, _ in out] == [True, True, False, False, False]
    assert all(err == w.HELD for _, err in out[2:])
    assert all("embed_retry_at" not in r for r in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 2])
async def test_a_pass_cuts_its_calls_before_its_deadline_and_writes_the_finished_ones(
    monkeypatch: pytest.MonkeyPatch,
    worker_env: dict[str, Any],  # noqa: F811
    concurrency: int,
) -> None:
    """Three orgs: the first one's call answers, the others hang. The pass cuts them at
    three quarters of its deadline, before the supervisor cancels it, writes the first
    org's vector and leaves the other stubs as they are, attempts unspent."""
    worker_env["stubs"][:] = [_stub(org=f"o{i}", memory_key=f"k{i}") for i in range(3)]
    worker_env["embedder"] = _Lanes(hangs=("o1", "o2"))
    monkeypatch.setattr(settings, "embedding_worker_concurrency", concurrency)
    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: 60.0)
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(w, "time", clock)
    with idle_time(asyncio.get_running_loop(), clock):
        async with asyncio.timeout(60.0):  # the supervisor's deadline (`_bounded_pass`)
            result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
    assert clock.t == 1045.0
    written = [r for batch in worker_env["inserted"] for r in batch]
    assert [(r["org"], r["embedding_dim"]) for r in written] == [("o0", 3)]
    assert result.embedded_count == 1 and result.failed_count == 0
    assert result.deferred == 2


class _Slow:
    """Each call takes `seconds`. A call of several texts fails, and so does a call of one
    text when `every_text_fails` (a provider refusing each text with a 403)."""

    model_name, dim = "fake-test", 3

    def __init__(self, seconds: float, *, every_text_fails: bool) -> None:
        self.seconds = seconds
        self.every_text_fails = every_text_fails

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        await asyncio.sleep(self.seconds)
        if len(texts) > 1 or self.every_text_fails:
            raise RuntimeError("refused")
        return [[1.0, 2.0, 3.0]]


async def _cut_pass(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, Any], embedder: _Slow
) -> w.EmbeddingWorkerResult:
    """A pass over 100 stubs, each with a key text, at the default 60 s deadline: isolating
    their 200 texts takes 203 calls, so at a quarter second a call or more the pass cuts
    them at 45 s."""
    env["stubs"][:] = [_stub(memory_key=f"k{i}", content_excerpt=f"v{i}") for i in range(100)]
    env["embedder"] = embedder

    def fill(r: dict[str, Any], _head: Any) -> w._Fill:
        return w._Fill(r["content_excerpt"], r["content_excerpt"], f"key {r['memory_key']}")

    monkeypatch.setattr(w, "_fill_of", fill)
    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: 60.0)
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(w, "time", clock)
    with idle_time(asyncio.get_running_loop(), clock):
        async with asyncio.timeout(60.0):  # the supervisor's deadline (`_bounded_pass`)
            result = await w.run_pass(EmbeddingWorkerConfig(batch_size=100))
    assert clock.t == 1045.0
    return result


@pytest.mark.asyncio
async def test_a_cut_call_spends_the_attempts_of_the_rows_it_found_failing(
    monkeypatch: pytest.MonkeyPatch,
    worker_env: dict[str, Any],  # noqa: F811
) -> None:
    """Every text fails, at 0.25 s a call: the 102 calls over the rows' own texts answer
    before the cut, and each row spends an attempt on its error. Held whole instead, the
    part would be isolated again every pass and its rows never poisoned."""
    result = await _cut_pass(monkeypatch, worker_env, _Slow(0.25, every_text_fails=True))
    assert result.failed_count == 100 and result.deferred == 0
    retries = [r for batch in worker_env["inserted"] for r in batch]
    assert len(retries) == 100
    assert {(r["embed_attempts"], r["embed_last_error"]) for r in retries} == {
        (1, "RuntimeError: refused")
    }


@pytest.mark.asyncio
async def test_a_cut_call_writes_the_rows_whose_texts_came_back(
    monkeypatch: pytest.MonkeyPatch,
    worker_env: dict[str, Any],  # noqa: F811
) -> None:
    """Batches fail and single texts embed, at 0.29 s a call: by the cut the rows' own texts
    and 52 of their key texts came back. Those 52 rows are written with both vectors; the
    other 48 wait for a later pass, attempts unspent."""
    result = await _cut_pass(monkeypatch, worker_env, _Slow(0.29, every_text_fails=False))
    assert result.embedded_count == 52 and result.failed_count == 0 and result.deferred == 48
    written = [r for batch in worker_env["inserted"] for r in batch]
    assert len(written) == 52
    assert all(r["embedding_dim"] == 3 and r["memory_key_embedding_dim"] == 3 for r in written)
