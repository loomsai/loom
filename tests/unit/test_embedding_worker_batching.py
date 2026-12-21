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
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import ProviderUnavailableError
from server.embedding.outage import PROBE_TEXT, UNPROBED_TEXTS, Outage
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


async def _embed_batch(
    e: Any, texts: list[str], outage: Outage | None = None
) -> list[tuple[list[float] | None, str]]:
    out: list[tuple[list[float] | None, str]] = []
    await w._embed_batch(e, texts, out, outage or Outage())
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


def _unavailable() -> ProviderUnavailableError:
    return ProviderUnavailableError(
        "the openai model m did not answer after its retries (HTTP 503)",
        provider="openai",
        model="m",
    )


class _Down:
    """A provider that answers only the calls in `answers`, by their texts, and refuses
    any call holding a text in `refused` with a 400. Any other call ends on the error the
    client raises once its own retries are spent."""

    model_name, dim = "fake-test", 3

    def __init__(
        self, answers: tuple[tuple[str, ...], ...] = (), refused: tuple[str, ...] = ()
    ) -> None:
        self.calls: list[list[str]] = []
        self.answers, self.refused = answers, refused

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if any(t in self.refused for t in texts):
            raise RuntimeError("400 this text is refused")
        if tuple(texts) in self.answers:
            return [[1.0, 2.0, 3.0] for _ in texts]
        raise _unavailable()


class _FailsOn:
    """A provider that is up, except that any call holding one of `texts` ends on the error
    the client raises once its retries are spent, as a server that answers an over-long
    input with a 500 every time does."""

    model_name, dim = "fake-test", 3

    def __init__(self, *texts: str) -> None:
        self.texts = set(texts)
        self.calls: list[list[str]] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.texts.intersection(texts):
            raise _unavailable()
        return [[1.0, 2.0, 3.0] for _ in texts]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "texts",
    [["a", "x", "b", "c"], ["x", "a", "b"], [f"t{i}" for i in range(150)] + ["x"]],
    ids=["among-few", "first", "halved"],
)
async def test_a_text_the_provider_does_not_answer_alone_waits_and_its_neighbours_embed(
    texts: list[str],
) -> None:
    """A batch the provider did not answer is isolated like any failed batch once it answers
    the probe: one text can draw a 5xx or a timeout every time. That text alone gets HELD,
    its attempt unspent."""
    out = await _embed_batch(_FailsOn("x"), texts)
    assert [err for _, err in out] == [w.HELD if t == "x" else "" for t in texts]
    assert [v is None for v, _ in out] == [t == "x" for t in texts]


@pytest.mark.asyncio
async def test_texts_never_answered_in_a_row_do_not_stand_for_the_provider() -> None:
    """Four of them lead the call, and the provider answered the probe after the batch:
    they wait, with no probe of their own, and the texts behind them embed. A probe after
    each would make a provider that answers the probe but no real text draw two calls per
    text."""
    bad = [f"x{i}" for i in range(4)]
    e = _FailsOn(*bad)
    out = await _embed_batch(e, [*bad, "a", "b"])
    assert [err for _, err in out] == [w.HELD] * 4 + ["", ""]
    assert e.calls == [[*bad, "a", "b"], [PROBE_TEXT], *([x] for x in bad), ["a"], ["b"]]


@pytest.mark.asyncio
async def test_a_text_not_answered_after_an_answered_one_is_probed_again() -> None:
    """The provider answered a text since the last probe, so it may have gone down since."""
    e = _FailsOn("x0", "x1")
    out = await _embed_batch(e, ["x0", "a", "x1"])
    assert [err for _, err in out] == [w.HELD, "", w.HELD]
    probe = [PROBE_TEXT]
    assert e.calls == [["x0", "a", "x1"], probe, ["x0"], ["a"], ["x1"], probe]


@pytest.mark.asyncio
@pytest.mark.parametrize("texts", [["a", "b", "c"], ["a"]], ids=["batch", "one-text"])
async def test_a_call_whose_probe_goes_unanswered_says_the_provider_is_down(
    texts: list[str],
) -> None:
    e, out = _Down(), []
    with pytest.raises(ProviderUnavailableError):
        await w._embed_batch(e, texts, out, outage := Outage())
    assert e.calls == [texts, [PROBE_TEXT]]
    assert out == [] and outage.down


@pytest.mark.asyncio
async def test_texts_not_answered_after_an_answered_probe_are_probed_again_every_few() -> None:
    """A run of texts the provider never answers sends a probe after every
    `UNPROBED_TEXTS` of them, so a provider that went down after the last probe is found
    within a few texts."""
    bad = [f"x{i}" for i in range(7)]
    e = _FailsOn(*bad)
    out = await _embed_batch(e, bad)
    assert [err for _, err in out] == [w.HELD] * 7
    probe = [PROBE_TEXT]
    assert UNPROBED_TEXTS == 4
    assert e.calls == [bad, probe, *([x] for x in bad[:5]), probe, ["x5"], ["x6"]]


@pytest.mark.asyncio
async def test_a_provider_that_goes_down_after_a_probe_is_found_within_a_few_texts() -> None:
    class _AnswersOneProbe(_Down):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            vectors = await super().embed_many(texts)
            self.answers = ()
            return vectors

    texts = [f"t{i}" for i in range(12)]
    e, out = _AnswersOneProbe(answers=((PROBE_TEXT,),)), []
    with pytest.raises(ProviderUnavailableError):
        await w._embed_batch(e, texts, out, outage := Outage())
    assert out == [(None, w.HELD)] * 4 and outage.down  # t4's error propagates
    probe = [PROBE_TEXT]
    assert e.calls == [texts, probe, *([t] for t in texts[:5]), probe]


@pytest.mark.asyncio
async def test_a_refused_text_says_the_provider_answers() -> None:
    """Another call found the provider down, then it refuses this call's text with a 400:
    that is an answer, so the next text it leaves unanswered sends a probe, and waits."""
    outage = Outage()
    outage.probes_unanswered = 1
    e = _Down(answers=((PROBE_TEXT,),), refused=("b",))
    out = await _embed_batch(e, ["b", "x"], outage)
    assert out == [(None, "RuntimeError: 400 this text is refused"), (None, w.HELD)]
    assert e.calls == [["b", "x"], ["b"], ["x"], [PROBE_TEXT]] and not outage.down


@pytest.mark.asyncio
async def test_once_the_provider_is_down_a_call_sends_no_probe() -> None:
    """Another call of the pass found it down: each text would wait out the same retries."""
    outage = Outage()
    outage.probes_unanswered = 1
    e = _Down()
    with pytest.raises(ProviderUnavailableError):
        await _embed_batch(e, ["a", "b"], outage)
    assert e.calls == [["a", "b"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "up"),
    [(RuntimeError("400 bad input"), True), (_unavailable(), False)],
    ids=["refused", "unanswered"],
)
async def test_only_a_probe_left_unanswered_says_the_provider_is_down(
    answer: Exception, up: bool
) -> None:
    class _Probe:
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            raise answer

    outage = Outage()
    assert await outage.probe(_Probe()) is up
    assert outage.down is not up


# The columns `find_embedding_stubs` returns (`_stub_rows`).
_STUB_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "memory_type",
    "scope",
    "content_excerpt",
    "embedding_model",
    "created_at",
    "embed_attempts",
    "run_id",
    "entities",
    "tags",
    "files",
    "concepts",
    "valid_at",
    "valid_to",
    "invalid_at",
    "expires_at",
    "temporal_anchor",
    "temporal_confidence",
    "reinforcement_count",
    "last_reinforced_at",
    "mentioned_at",
    "source_resource_id",
    "status",
    "confidence",
    "memory_key_embedding",
    "memory_key_embedding_dim",
    "source_class",
    "verified",
    "conflict_checked_at",
    "content_sha256",
    "version",
)


@pytest.fixture
def stub_store(
    monkeypatch: pytest.MonkeyPatch,
    worker_env: dict[str, Any],  # noqa: F811
) -> tuple[dict[str, Any], ManualClock, Any]:
    """`worker_env` with `find_embedding_stubs` choosing as its statement does (no
    `embed_failed_at`, attempts left, `embed_retry_at` passed; of the newest `batch_size`
    x 4 by version, the oldest `batch_size` by `created_at`) and returning the columns it
    selects, over stubs that each pass's rows replace, and every clock the pass reads on
    one `ManualClock`. Returns the env, the clock, and a function that runs one pass and
    lands its rows."""
    from server.memory import store as memory_repo
    from server.workers import holds

    stubs: list[dict[str, Any]] = worker_env["stubs"]
    clock = ManualClock(t=1000.0)
    epoch = datetime(2030, 1, 1, tzinfo=UTC)

    def now() -> datetime:
        return epoch + timedelta(seconds=clock.t)

    async def find_stubs(**kw: Any) -> list[dict[str, Any]]:
        due = [
            s
            for s in stubs
            if s.get("embed_failed_at") is None
            and int(s.get("embed_attempts") or 0) < kw["max_attempts"]
            and (s.get("embed_retry_at") is None or s["embed_retry_at"] <= now())
        ]
        window = sorted(due, key=lambda s: -int(s["version"]))[: kw["batch_size"] * 4]
        window.sort(key=lambda s: (s["created_at"] or datetime.min).replace(tzinfo=None))
        return [{c: s[c] for c in _STUB_COLUMNS if c in s} for s in window[: kw["batch_size"]]]

    async def one_pass() -> w.EmbeddingWorkerResult:
        worker_env["inserted"].clear()
        result = await w.run_pass(EmbeddingWorkerConfig(batch_size=10))
        landed = {r["memory_key"]: r for batch in worker_env["inserted"] for r in batch}
        stubs[:] = [
            r for s in stubs if (r := landed.get(s["memory_key"], s)).get("embedding_dim") == 0
        ]
        return result

    monkeypatch.setattr(memory_repo, "find_embedding_stubs", find_stubs)
    monkeypatch.setattr(w, "utc_now", now)
    monkeypatch.setattr(w, "time", clock)
    monkeypatch.setattr(holds, "time", clock)
    return worker_env, clock, one_pass


def _stubs(*texts: str, **over: Any) -> list[dict[str, Any]]:
    return [_stub(memory_key=f"k{t}", content_excerpt=t, embedding_dim=0, **over) for t in texts]


@pytest.mark.asyncio
async def test_a_provider_outage_holds_the_rows_and_spends_no_attempt(
    stub_store: tuple[dict[str, Any], ManualClock, Any],
) -> None:
    """The provider answers no call for as many passes as a row has attempts. Each pass
    sends the batch and then the probe, and the rows wait out their hold with no attempt
    spent. Charged an attempt each, after a call per row each pass, every row would be
    given up on by the fifth pass, and recovery would never fill it once the provider is
    back."""
    env, clock, one_pass = stub_store
    env["stubs"][:] = _stubs("a", "b", "c")
    env["embedder"] = emb = _Down()
    for n in range(1, EmbeddingWorkerConfig().max_attempts + 1):
        result = await one_pass()
        assert emb.calls == [["a", "b", "c"], [PROBE_TEXT]] * n
        assert result.failed_count == result.poisoned_count == result.deferred == 0
        retries = [r for batch in env["inserted"] for r in batch]
        assert len(retries) == 3
        for r in retries:
            assert (r["embed_attempts"], r["embed_failed_at"]) == (0, None)
            assert r["embed_last_error"] == w.HELD
            assert r["embed_retry_at"] == w.utc_now() + timedelta(seconds=30)
        clock.advance(15)
        assert await one_pass() == w.EmbeddingWorkerResult()  # still held: none taken
        clock.advance(16)
    env["embedder"] = _Down(answers=(("a", "b", "c"),))
    result = await one_pass()
    assert result.embedded_count == 3 and env["stubs"] == []


@pytest.mark.asyncio
async def test_a_text_the_provider_never_answers_holds_only_its_own_row(
    stub_store: tuple[dict[str, Any], ManualClock, Any],
) -> None:
    """A server that answers one input with a 500 every time: its batch is isolated, the
    other rows are embedded, and that row waits on its own, its attempts unspent however
    many passes it lasts. Its writer's next row does not wait behind it."""
    env, clock, one_pass = stub_store
    env["stubs"][:] = _stubs("a", "x", "b", "c")
    env["embedder"] = emb = _FailsOn("x")
    result = await one_pass()
    probe = [PROBE_TEXT]
    assert emb.calls == [["a", "x", "b", "c"], probe, ["a"], ["x"], probe, ["b"], ["c"]]
    assert [r["memory_key"] for r in result.embedded] == ["ka", "kb", "kc"]
    assert result.failed_count == result.poisoned_count == result.deferred == 0
    (held,) = env["stubs"]
    assert (held["memory_key"], held["embed_last_error"], held["embed_attempts"]) == (
        "kx",
        w.HELD,
        0,
    )
    assert held["embed_retry_at"] == w.utc_now() + timedelta(seconds=30)
    env["stubs"] += _stubs("d")
    clock.advance(1)
    result = await one_pass()
    assert result.embedded == [{"namespace": "n", "memory_key": "kd"}]
    for _ in range(EmbeddingWorkerConfig().max_attempts):
        clock.advance(31)
        assert (await one_pass()).failed_count == 0
    (held,) = env["stubs"]
    assert (held["embed_attempts"], held["embed_failed_at"]) == (0, None)


@pytest.mark.asyncio
async def test_texts_never_answered_at_the_front_of_a_call_hold_back_no_row(
    stub_store: tuple[dict[str, Any], ManualClock, Any],
) -> None:
    """Four texts the provider never answers lead their writer's call at every pass once
    their hold ends: the rows behind them embed each time, and theirs wait on their own,
    never charged."""
    env, clock, one_pass = stub_store
    bad = [f"x{i}" for i in range(4)]
    env["stubs"][:] = _stubs(*bad, "a")
    env["embedder"] = _FailsOn(*bad)
    assert (await one_pass()).embedded == [{"namespace": "n", "memory_key": "ka"}]
    for n in range(EmbeddingWorkerConfig().max_attempts):
        clock.advance(31)
        env["stubs"] += _stubs(f"b{n}")
        result = await one_pass()
        assert result.embedded == [{"namespace": "n", "memory_key": f"kb{n}"}]
        assert result.failed_count == result.deferred == 0
    assert [(s["memory_key"], s["embed_attempts"], s["embed_failed_at"]) for s in env["stubs"]] == [
        (f"k{x}", 0, None) for x in bad
    ]


class _SlowFailsOn(_FailsOn):
    """`_FailsOn`, each call taking 4 s."""

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        await asyncio.sleep(4)
        return await super().embed_many(texts)


@pytest.mark.asyncio
async def test_texts_the_cut_finds_unanswered_alone_wait_and_the_next_pass_takes_the_rows_behind(
    monkeypatch: pytest.MonkeyPatch,
    stub_store: tuple[dict[str, Any], ManualClock, Any],
) -> None:
    """The provider answers the probe but none of a writer's first ten texts, at 4 s a call:
    by the cut at 45 s, eight of them came back unanswered alone. Those rows wait 30 s, no
    attempt spent, and the next pass takes the rows behind them. Left with no retry time,
    they would lead every pass, and each pass's cut would find the same texts."""
    env, clock, one_pass = stub_store
    bad = [f"x{i}" for i in range(10)]
    good = [f"a{i}" for i in range(10)]
    env["stubs"][:] = _stubs(*bad, *good)
    env["embedder"] = emb = _SlowFailsOn(*bad)
    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: 60.0)
    with idle_time(asyncio.get_running_loop(), clock):
        async with asyncio.timeout(60.0):  # the supervisor's deadline (`_bounded_pass`)
            result = await one_pass()
    probe = [PROBE_TEXT]
    assert clock.t == 1045.0
    # x8's call is cut before it answers.
    assert emb.calls == [bad, probe, *([x] for x in bad[:5]), probe, *([x] for x in bad[5:8])]
    assert result.failed_count == result.poisoned_count == 0 and result.deferred == 2
    held = [r for batch in env["inserted"] for r in batch]
    assert [r["memory_key"] for r in held] == [f"k{x}" for x in bad[:8]]
    for r in held:
        assert (r["embed_attempts"], r["embed_last_error"]) == (0, w.HELD)
        assert r["embed_retry_at"] == w.utc_now() + timedelta(seconds=30)
    clock.advance(1)
    env["embedder"] = emb = _FailsOn(*bad)
    result = await one_pass()
    assert emb.calls[0] == [*bad[8:], *good[:8]]
    assert [r["memory_key"] for r in result.embedded] == [f"k{a}" for a in good[:8]]


class _DownFor:
    """Answers every call but those for `org`, as a gateway that answers one org's
    identity with a retryable status does."""

    model_name, dim = "fake-test", 3

    def __init__(self, org: str) -> None:
        self.org = org
        self.calls: list[str] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(customer.current())
        if customer.current() == self.org:
            raise _unavailable()
        return [[1.0, 2.0, 3.0] for _ in texts]


@pytest.mark.asyncio
async def test_an_orgs_own_outage_holds_back_older_rows_while_its_rows_fill_the_selection(
    stub_store: tuple[dict[str, Any], ManualClock, Any],
) -> None:
    """One org's calls go unanswered and its 50 stubs are newer than another org's one.
    The statement takes the oldest 10 of the newest 40, so the first pass calls for 10 of
    the org's rows and holds the org; the next selections still take its other rows, which
    are held without a call, 10 a pass, until its rows no longer fill the window. The other
    org's row embeds at the third pass, within the first hold, and no row is charged. A
    writer with more newer stubs than the passes of one hold take keeps that row waiting
    until its outage ends."""
    env, clock, one_pass = stub_store
    at = datetime(2030, 1, 1)
    env["stubs"][:] = [
        _stub(org="globex", memory_key="kg", embedding_dim=0, version=1, created_at=at)
    ] + [
        _stub(
            org="acme",
            memory_key=f"k{i}",
            content_excerpt=f"a{i}",
            embedding_dim=0,
            version=100 + i,
            created_at=at + timedelta(seconds=i + 1),
        )
        for i in range(50)
    ]
    env["embedder"] = emb = _DownFor("acme")
    embedded: list[list[str]] = []
    for _ in range(4):
        embedded.append([r["memory_key"] for r in (await one_pass()).embedded])
        clock.advance(5)
    assert embedded == [[], [], ["kg"], []]
    assert emb.calls == ["acme", "acme", "globex"]  # the call and its probe, then globex's
    assert {s["embed_attempts"] for s in env["stubs"]} == {0}


@pytest.mark.asyncio
async def test_an_outage_starts_no_other_call_of_the_pass(
    monkeypatch: pytest.MonkeyPatch,
    stub_store: tuple[dict[str, Any], ManualClock, Any],
) -> None:
    """Five orgs, a call of one text each: once the first and the probe after it go
    unanswered, the pass starts no other. Its row is held; the others are left for the next
    pass as they are, nothing written for them."""
    env, _clock, one_pass = stub_store
    env["stubs"][:] = [
        _stub(org=f"o{i}", memory_key=f"k{i}", content_excerpt=f"v{i}", embedding_dim=0)
        for i in range(5)
    ]
    env["embedder"] = emb = _Down()
    monkeypatch.setattr(settings, "embedding_worker_concurrency", 1)
    result = await one_pass()
    assert emb.calls == [["v0"], [PROBE_TEXT]]
    assert result.deferred == 4
    held = [r for batch in env["inserted"] for r in batch]
    assert [(r["org"], r["embed_last_error"], r["embed_attempts"]) for r in held] == [
        ("o0", w.HELD, 0)
    ]


@pytest.mark.asyncio
async def test_an_outage_keeps_the_vectors_that_came_back_and_charges_a_refused_text(
    stub_store: tuple[dict[str, Any], ManualClock, Any],
) -> None:
    """A batch the provider refuses for one text is isolated: one text embeds, the refused
    one is charged its attempt, then the provider leaves the next text unanswered, and the
    probe after it. The vector already bought is written and the rows not answered wait,
    attempts unspent."""
    env, _clock, one_pass = stub_store
    env["stubs"][:] = _stubs("a", "b", "c", "d", "e")
    env["embedder"] = emb = _Down(answers=(("a",),), refused=("b",))
    result = await one_pass()
    assert emb.calls == [["a", "b", "c", "d", "e"], ["a"], ["b"], ["c"], [PROBE_TEXT]]
    assert result.embedded == [{"namespace": "n", "memory_key": "ka"}]
    rows = {r["memory_key"]: r for batch in env["inserted"] for r in batch}
    assert (rows["kb"]["embed_attempts"], rows["kb"]["embed_last_error"]) == (
        1,
        "RuntimeError: 400 this text is refused",
    )
    assert [
        (rows[k]["embed_attempts"], rows[k]["embed_last_error"]) for k in ("kc", "kd", "ke")
    ] == [(0, w.HELD)] * 3
