"""A call the provider does not answer after the client's own retries is no stub's failure:
code embedding recovery leaves the stub as it is, with no attempt spent, and sends a probe.
When the provider answers the probe, a text it did not answer alone waits while its
neighbours embed. When it does not, the org sends no other call that pass, and the table
reads past its stubs; a second org's probe unanswered after that means the provider is
down, and the pass sends no other call, unless an earlier pass set that org aside too.
Charging each stub an attempt would mark every one failed by the attempt cap, and
recovery never fills a failed row once the provider is back. A text the provider refuses
is still charged to its row."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.code.workers import embed_recovery as w
from server.core.errors import ProviderUnavailableError
from server.embedding.outage import UNPROBED_TEXTS, Outage
from server.llm import customer
from server.settings import settings
from tests.unit.test_code_embed_recovery_reuse import _Repo
from tests.unit.test_workers_poll_the_work import _chunk_stub, _FakeCodeRepo, _summary_stub


def _unavailable() -> ProviderUnavailableError:
    return ProviderUnavailableError(
        "the openai model m did not answer after its retries (HTTP 503)",
        provider="openai",
        model="m",
    )


class _Down:
    """Answers no call while `down`, nor a call of an org in `down_for` or holding a text in
    `unanswered`; refuses any call holding a text in `refused` with a 400; otherwise embeds.
    Counts the calls per org."""

    model_name, dim = "fake-ngram-8", 8

    def __init__(self, refused: tuple[str, ...] = (), unanswered: tuple[str, ...] = ()) -> None:
        self.down, self.down_for = True, set[str]()
        self.refused, self.unanswered = refused, unanswered
        self.calls: dict[str, int] = {}

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        org = customer.current()
        self.calls[org] = self.calls.get(org, 0) + 1
        if any(t in self.refused for t in texts):
            raise RuntimeError("400 this text is refused")
        if self.down or org in self.down_for or any(t in self.unanswered for t in texts):
            raise _unavailable()
        return [[0.5] * self.dim for _ in texts]


def _stub(org: str, i: int) -> dict[str, Any]:
    return {"org": org, "namespace": "team-a", "context_text": f"def f{i}()", "embed_attempts": 0}


async def _embed(
    rows: list[dict[str, Any]],
    embedder: Any,
    result: w.CodeEmbedRecoveryResult,
    calls: w.OrgCalls | None = None,
) -> _Repo:
    repo = _Repo()
    await w._embed_rows(
        repo,
        "code_chunks",
        rows,
        embedder,
        text_of=lambda r: str(r["context_text"]),
        max_attempts=settings.code_embed_max_attempts,
        result=result,
        calls=calls or w.OrgCalls(),
        refused=[],
    )
    return repo


def test_an_outage_spends_no_attempt_however_many_passes_it_lasts() -> None:
    """As many passes as a stub has attempts, each sending the batch and the probe: the
    stubs stay as they are."""
    stubs = [_stub("acme", i) for i in range(4)]
    emb = _Down()
    for n in range(1, settings.code_embed_max_attempts + 1):
        result, calls = w.CodeEmbedRecoveryResult(), w.OrgCalls()
        repo = asyncio.run(_embed([dict(s) for s in stubs], emb, result, calls))
        assert repo.written == []  # no stub rewritten: no attempt, no failed stamp
        assert emb.calls == {"acme": n * 2}
        assert result.provider_unavailable == 4 and calls.aside == {"acme"}
        assert result.failed == result.poisoned == 0


def test_a_text_not_answered_alone_is_left_and_its_neighbours_embed() -> None:
    """A server that answers one input with a 500 every time: the batch is isolated, and only
    that text's stub is left as it is."""
    emb = _Down(unanswered=("def f1()",))
    emb.down = False
    result, calls = w.CodeEmbedRecoveryResult(), w.OrgCalls()
    repo = asyncio.run(_embed([_stub("acme", i) for i in range(3)], emb, result, calls))
    assert [r["context_text"] for r in repo.written] == ["def f0()", "def f2()"]
    assert all(r["embedding_dim"] == 8 for r in repo.written)
    assert result.provider_unavailable == 1 and result.failed == 0
    assert calls.aside == set()


def test_an_org_whose_calls_go_unanswered_is_set_aside_and_the_others_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One org's calls go unanswered (a gateway's 429 for its identity alone), another's
    answer: the first org's other calls are not sent, and the second org's stubs embed."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 3)  # two groups for acme
    emb = _Down()
    emb.down, emb.down_for = False, {"acme"}
    rows = [_stub("acme", i) for i in range(6)] + [_stub("globex", i) for i in range(2)]
    result, calls = w.CodeEmbedRecoveryResult(), w.OrgCalls()
    repo = asyncio.run(_embed(rows, emb, result, calls))
    assert emb.calls == {"acme": 2, "globex": 1}
    assert [(r["org"], r["embedding_dim"]) for r in repo.written] == [("globex", 8)] * 2
    assert calls.aside == {"acme"} and not calls.provider_down
    assert result.provider_unavailable == 6 and result.failed == 0


def test_a_second_org_whose_probe_goes_unanswered_stops_the_pass() -> None:
    rows = [_stub(org, i) for org in ("acme", "globex", "initech") for i in range(3)]
    emb, result, calls = _Down(), w.CodeEmbedRecoveryResult(), w.OrgCalls()
    repo = asyncio.run(_embed(rows, emb, result, calls))
    assert emb.calls == {"acme": 2, "globex": 2}
    assert repo.written == []
    assert calls.aside == {"acme", "globex"} and calls.provider_down
    assert result.provider_unavailable == 9 and result.failed == 0


def test_the_outage_is_a_failed_leg_of_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.workers import pass_context

    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)

    async def run() -> pass_context.PassContext:
        with pass_context.ensure_pass("code_embed_recovery") as ctx:
            await _embed([_stub("acme", i) for i in range(4)], _Down(), w.CodeEmbedRecoveryResult())
            return ctx

    ctx = asyncio.run(run())
    assert ctx.count == 1
    assert ctx.first() == ("embed:acme", "ProviderUnavailableError", str(_unavailable()))


def test_the_vectors_bought_before_the_provider_went_down_are_written() -> None:
    """The batch holds a text the provider never answers, so it is sent per text; the first
    text embeds, then the provider goes down: the vector is written, and the stubs not
    answered, those never sent included, stay."""

    class _GoesDown(_Down):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            got = await super().embed_many(texts)
            self.down = texts == ["def f0()"]
            return got

    emb = _GoesDown(unanswered=("def f1()",))
    emb.down = False
    result, calls = w.CodeEmbedRecoveryResult(), w.OrgCalls()
    repo = asyncio.run(_embed([_stub("acme", i) for i in range(4)], emb, result, calls))
    assert emb.calls == {"acme": 5}  # the batch, the probe, f0, f1 and the probe
    assert [(r["context_text"], r["embedding_dim"]) for r in repo.written] == [("def f0()", 8)]
    assert result.provider_unavailable == 3 and calls.aside == {"acme"}


def test_texts_not_answered_after_an_answered_probe_send_no_probe_of_their_own() -> None:
    """The batch's probe was answered and no text since: a provider that answers the probe
    but no real text draws about one call per text, not two."""
    emb = _Down(unanswered=("def f0()", "def f1()"))
    emb.down = False
    texts = ["def f0()", "def f1()", "def f2()"]
    vectors, failures = asyncio.run(w._vectors_for(emb, texts, Outage()))
    assert set(vectors) == {2} and failures == {}
    assert emb.calls == {"": 5}  # the batch, the probe, then each text alone


def test_texts_not_answered_after_an_answered_probe_are_probed_again_every_few() -> None:
    """A run of texts the provider never answers sends a probe after every
    `UNPROBED_TEXTS` of them, so a provider that went down after the last probe is found
    within a few texts, not after every text of the call has waited out its retries."""
    texts = [f"def x{i}()" for i in range(7)]
    emb = _Down(unanswered=tuple(texts))
    emb.down = False
    assert asyncio.run(w._vectors_for(emb, texts, Outage())) == ({}, {})
    assert UNPROBED_TEXTS == 4
    assert emb.calls == {"": 10}  # the batch, the probe, x0-x4, the probe, x5 and x6


def test_a_provider_that_goes_down_after_a_probe_is_found_within_a_few_texts() -> None:
    class _UpOnce(_Down):
        """Goes down once it answers a call: here, the probe after the batch."""

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            vectors = await super().embed_many(texts)
            self.down = True
            return vectors

    texts = [f"def f{i}()" for i in range(12)]
    emb, outage = _UpOnce(unanswered=tuple(texts)), Outage()
    emb.down = False
    assert asyncio.run(w._vectors_for(emb, texts, outage)) == ({}, {})
    assert outage.down
    # The batch, the probe it answered, f0-f4, and the probe that found it down: f5-f11
    # are not sent.
    assert emb.calls == {"": 8}


def test_a_refused_text_is_an_answer_between_two_orgs_unanswered_probes() -> None:
    """Every text of the second org is refused with a 400: the provider answered, so the
    third org's unanswered probe sets that org aside without saying the provider is down."""
    emb = _Down(refused=tuple(f"def f{i}()" for i in range(3, 6)))
    emb.down, emb.down_for = False, {"acme", "initech"}
    rows = [_stub("acme", i) for i in range(3)] + [_stub("globex", i) for i in range(3, 6)]
    rows += [_stub("initech", i) for i in range(6, 9)]
    result, calls = w.CodeEmbedRecoveryResult(), w.OrgCalls()
    asyncio.run(_embed(rows, emb, result, calls))
    assert calls.aside == {"acme", "initech"} and not calls.provider_down
    assert result.failed == 3 and result.provider_unavailable == 6


@pytest.mark.parametrize("down", [True, False], ids=["provider-down", "text-never-answered"])
def test_a_call_of_one_text_not_answered_is_not_sent_again(down: bool) -> None:
    outage, emb = Outage(), _Down(unanswered=("def f0()",))
    emb.down = down
    assert asyncio.run(w._vectors_for(emb, ["def f0()"], outage)) == ({}, {})
    assert emb.calls == {"": 2} and outage.down is down


def test_a_text_never_answered_after_another_orgs_outage_does_not_stand_for_the_provider() -> None:
    """One org's calls go unanswered, then another org's batch holds a text the provider
    answers with a 500 every time, first: that org's batch is sent per text, its other
    texts embed, and the pass goes on."""
    emb = _Down(unanswered=("def f0()",))
    emb.down, emb.down_for = False, {"acme"}
    rows = [_stub("acme", i) for i in range(3)] + [
        _stub(o, i) for o in ("globex", "initech") for i in range(3)
    ]
    result, calls = w.CodeEmbedRecoveryResult(), w.OrgCalls()
    repo = asyncio.run(_embed(rows, emb, result, calls))
    assert [(r["org"], r["context_text"]) for r in repo.written] == [
        (o, f"def f{i}()") for o in ("globex", "initech") for i in (1, 2)
    ]
    assert calls.aside == {"acme"} and not calls.provider_down


def test_a_refused_text_is_still_its_rows_failure() -> None:
    emb = _Down(refused=("def f0()",))
    emb.down = False
    vectors, failures = asyncio.run(w._vectors_for(emb, ["def f0()", "def f1()"], Outage()))
    assert set(vectors) == {1} and failures == {0: "400 this text is refused"}


class _Cfg:
    def __init__(self, org: str, ns: str) -> None:
        self.org, self.namespace, self.embed_reuse_from = org, ns, ""


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`run_pass` over a `_FakeCodeRepo` of the given stubs and configured repositories, with
    no full scan due, the watermarks at 50, and a provider that is down. Returns the repo and
    the embedder."""
    from server.code.domain.index import repos as repos_mod
    from server.code.store import index as code_index
    from server.embedding import embedder as emb_mod

    emb = _Down()

    def setup(
        stubs: dict[str, list[dict[str, Any]]], repos: list[tuple[str, str]]
    ) -> tuple[_FakeCodeRepo, _Down]:
        repo = _FakeCodeRepo(stubs)
        monkeypatch.setattr(repos_mod, "configured_repos", lambda: [_Cfg(*r) for r in repos])
        monkeypatch.setattr(code_index, "CodeRepo", lambda: repo)
        return repo, emb

    monkeypatch.setattr(emb_mod, "get_embedder", lambda: emb)
    monkeypatch.setattr(settings, "code_embed_recovery_full_scan_seconds", 1800)
    monkeypatch.setattr(w, "_watermark", {"code_chunks": 50, "code_summaries": 50})
    monkeypatch.setattr(w, "_full_scan_at", time.monotonic())
    monkeypatch.setattr(w, "_unpublished", set())
    monkeypatch.setattr(w, "_key_refused_since", {})
    monkeypatch.setattr(w, "_org_calls", w.OrgCalls())
    return setup


def test_the_stubs_an_outage_left_are_read_again_once_the_provider_answers(scans: Any) -> None:
    """The scan's watermark would pass over the stubs the outage left, and only the next
    full scan would read them again. The org's summaries send no call either."""
    repo, emb = scans(
        {
            "code_chunks": [_chunk_stub(f"n{i}", i, 100 * i) for i in (1, 2, 3)],
            "code_summaries": [_summary_stub(f"n{i}", i, 100 * i) for i in (1, 2, 3)],
        },
        [("o", f"n{i}") for i in (1, 2, 3)],
    )
    result = asyncio.run(w.run_pass())
    assert result.provider_unavailable == 3 and result.rows_written == 0
    assert emb.calls == {"o": 2}  # the first namespace's call and the probe
    assert not [c for c in repo.calls if c[:2] == ("rows", "code_summaries")]
    assert w._watermark == {"code_chunks": 50, "code_summaries": 50}
    emb.down = False
    result = asyncio.run(w.run_pass())
    assert (result.chunks_embedded, result.summaries_embedded) == (3, 3)
    assert w._watermark == {"code_chunks": 300, "code_summaries": 300}


@pytest.mark.parametrize("text", ["def f2()", "def f3()"], ids=["between", "last"])
def test_a_text_left_while_the_provider_answers_waits_for_the_full_scan(
    scans: Any, text: str
) -> None:
    """The provider answered the probe after the text it left: the page is not read again."""
    stubs = [{**_chunk_stub("n1", i, 100 * i), "context_text": f"def f{i}()"} for i in (1, 2, 3)]
    _repo, emb = scans({"code_chunks": stubs}, [("o", "n1")])
    emb.down, emb.unanswered = False, (text,)
    result = asyncio.run(w.run_pass())
    assert result.chunks_embedded == 2 and result.provider_unavailable == 1
    assert w._org_calls.aside == set() and w._watermark["code_chunks"] == 300


def test_texts_never_answered_at_the_front_of_a_page_hold_back_no_stub(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """Four texts the provider never answers lead the page: the stubs after them embed in
    the same pass and the watermark moves past them, so the next pass reads on. The next
    full scan sends them again, and never charges them."""
    bad = [{**_chunk_stub("n1", i, 100 * i), "context_text": f"def f{i}()"} for i in range(1, 5)]
    stubs = bad + [_chunk_stub("n1", i, 100 * i) for i in (5, 6)]
    repo, emb = scans({"code_chunks": stubs}, [("o", "n1")])
    emb.down, emb.unanswered = False, tuple(r["context_text"] for r in bad)

    def run() -> w.CodeEmbedRecoveryResult:
        result = asyncio.run(w.run_pass())
        repo.embedded = {"code_chunks": [r for _table, rows in repo.inserted for r in rows]}
        return result

    result = run()
    assert result.chunks_embedded == 2 and result.provider_unavailable == 4
    assert w._watermark["code_chunks"] == 600
    stubs.append(_chunk_stub("n1", 7, 700))
    assert run().chunks_embedded == 1
    monkeypatch.setattr(w, "_full_scan_at", 0.0)
    result = run()
    assert result.full_scan and result.provider_unavailable == 4
    assert {r["path"] for r in repo.embedded["code_chunks"]} == {f"src/{i}.py" for i in (5, 6, 7)}


def test_a_chain_cut_short_after_an_org_is_set_aside_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """The page read without the org set aside is a chain of superseded stub versions cut
    short: it tells nothing of the provider, so the watermark stays past it and the next
    pass reads on instead of the same pages."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 1)  # two orgs: 2 keys a page
    monkeypatch.setattr(w, "_MAX_SCANS_PER_TABLE", 1)
    acme = {**_chunk_stub("team-a", 1, 100), "org": "acme"}
    stale = [{**_chunk_stub("team-a", i, v), "org": "globex"} for i, v in ((2, 150), (3, 200))]
    live = {**_chunk_stub("team-a", 4, 300), "org": "globex"}
    repo, emb = scans(
        {"code_chunks": [acme, *stale, live]}, [("acme", "team-a"), ("globex", "team-a")]
    )
    repo.embedded = {"code_chunks": [{**r, "version": 260, "embedding_dim": 8} for r in stale]}
    emb.down, emb.down_for = False, {"acme"}
    asyncio.run(w.run_pass())
    assert w._org_calls.aside == {"acme"} and w._watermark["code_chunks"] == 200
    assert asyncio.run(w.run_pass()).chunks_embedded == 1


def test_a_table_that_left_no_stub_keeps_its_watermark(scans: Any) -> None:
    """The chunks end on an org set aside; the other org's summary sends no call (its text
    is empty), so the summaries left nothing, and their watermark is not put back."""
    chunk = {**_chunk_stub("n1", 1, 100), "org": "acme"}
    summary = {**_summary_stub("n1", 1, 200), "org": "globex", "summary": ""}
    _repo, emb = scans(
        {"code_chunks": [chunk], "code_summaries": [summary]}, [("acme", "n1"), ("globex", "n1")]
    )
    emb.down, emb.down_for = False, {"acme"}
    result = asyncio.run(w.run_pass())
    assert result.provider_unavailable == 1 and result.failed == 1
    assert w._watermark == {"code_chunks": 50, "code_summaries": 200}


def test_the_watermark_goes_back_only_to_the_page_the_outage_left(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """The chain's first page held only superseded stub versions, so the next pass need not
    read it again: the watermark goes back to the floor of the page that held live stubs."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 3)  # one org: 3 keys a page
    stale = [_chunk_stub("n1", i, 100 + i) for i in range(3)]
    live = [_chunk_stub("n1", i, 200 + i) for i in range(3, 6)]
    repo, emb = scans({"code_chunks": stale + live}, [("o", "n1")])
    repo.embedded = {"code_chunks": [{**r, "version": 150, "embedding_dim": 8} for r in stale]}
    result = asyncio.run(w.run_pass())
    assert result.scans >= 2 and w._org_calls.aside == {"o"}
    assert w._watermark["code_chunks"] == 102


def test_a_table_the_provider_being_down_skips_keeps_its_scan_from_zero(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """A full-scan pass stops on the chunks: the next pass reads the summaries from version
    0, every org's, so a summary stub below their watermark is not left to the next full
    scan."""
    orgs = ["a", "a", "b", "b"]  # a's probe goes unanswered, then b's
    chunks = [{**_chunk_stub("team-a", i, 100 * i), "org": o} for i, o in enumerate(orgs, 1)]
    summaries = [
        {**_summary_stub("team-a", i, v), "org": o} for i, o, v in ((1, "a", 40), (2, "c", 60))
    ]
    _repo, emb = scans(
        {"code_chunks": chunks, "code_summaries": summaries},
        [("a", "team-a"), ("b", "team-a"), ("c", "team-a")],
    )
    monkeypatch.setattr(w, "_full_scan_at", 0.0)  # this pass scans from version 0
    result = asyncio.run(w.run_pass())
    assert result.full_scan and w._org_calls.provider_down and result.summaries_embedded == 0
    assert w._watermark["code_summaries"] == 0
    emb.down = False
    result = asyncio.run(w.run_pass())
    assert not result.full_scan and result.summaries_embedded == 2


def test_a_table_no_org_is_left_to_call_on_keeps_its_scan_from_zero(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """The only org is set aside on the chunks of a full-scan pass: the summaries send no
    call, and the next pass reads them from version 0."""
    chunks = [{**_chunk_stub("team-a", i, 100 * i), "org": "a"} for i in range(1, 4)]
    below = {**_summary_stub("team-a", 1, 40), "org": "a"}
    _repo, emb = scans({"code_chunks": chunks, "code_summaries": [below]}, [("a", "team-a")])
    monkeypatch.setattr(w, "_full_scan_at", 0.0)
    result = asyncio.run(w.run_pass())
    assert w._org_calls.aside == {"a"} and not w._org_calls.provider_down
    assert w._watermark == {"code_chunks": 0, "code_summaries": 0}
    emb.down = False
    result = asyncio.run(w.run_pass())
    assert (result.chunks_embedded, result.summaries_embedded) == (3, 1)


def test_a_page_an_unanswered_org_fills_does_not_hold_back_the_others(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """One org's calls go unanswered and its stubs fill the page: the table reads the next
    page without them, and the other org's stubs embed in the same pass. The provider
    answered, so the outage was the org's own: the next pass is past the page, and the
    next full scan reads its stubs again."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)  # 4 keys a page
    acme = [{**_chunk_stub("team-a", i, 100 * i), "org": "acme"} for i in range(1, 5)]
    globex = [{**_chunk_stub("team-a", i, 100 * i), "org": "globex"} for i in (5, 6)]
    repo, emb = scans({"code_chunks": acme + globex}, [("acme", "team-a"), ("globex", "team-a")])
    emb.down, emb.down_for = False, {"acme"}
    result = asyncio.run(w.run_pass())
    assert w._org_calls.aside == {"acme"} and result.chunks_embedded == 2
    assert w._watermark["code_chunks"] == 600
    calls = dict(emb.calls)
    assert asyncio.run(w.run_pass()).keys_seen == 0 and emb.calls == calls
    emb.down_for, inserts = set(), len(repo.inserted)
    monkeypatch.setattr(w, "_full_scan_at", 0.0)
    asyncio.run(w.run_pass())
    written = [r for _table, rows in repo.inserted[inserts:] for r in rows if r["org"] == "acme"]
    assert len(written) == 4 and all(r["embedding_dim"] == 8 for r in written)


def _passes_until_every_stub_embeds(
    repo: _FakeCodeRepo, emb: _Down, passes: int
) -> list[tuple[int, int, dict[str, int]]]:
    """Runs `passes` passes, landing each one's vectors, and returns per pass the chunks and
    summaries it embedded and the calls it sent per org."""
    out: list[tuple[int, int, dict[str, int]]] = []
    for _ in range(passes):
        before = dict(emb.calls)
        result = asyncio.run(w.run_pass())
        repo.embedded = {
            table: [r for t, rows in repo.inserted if t == table for r in rows]
            for table in ("code_chunks", "code_summaries")
        }
        calls = {o: n - before.get(o, 0) for o, n in emb.calls.items() if n > before.get(o, 0)}
        out.append((result.chunks_embedded, result.summaries_embedded, calls))
    return out


@pytest.mark.parametrize("batch", [3, 2], ids=["same-page", "next-page"])
@pytest.mark.parametrize("unanswered", ["ab", "abc", "abcd"])
def test_orgs_whose_calls_go_unanswered_do_not_hold_back_another(
    monkeypatch: pytest.MonkeyPatch, scans: Any, batch: int, unanswered: str
) -> None:
    """Two to four orgs' calls go unanswered (a gateway's retryable status for their
    identities alone) and their stubs are the oldest: a pass that reaches none of the other
    org's calls cannot tell that from the provider being down. The orgs it set aside go
    last at the next passes, so the other org's chunks and summary embed, on the page with
    their stubs or on the one read past them, at the first pass that reaches its calls
    before two orgs no earlier pass set aside. After that a pass costs the calls of one of
    those orgs at most."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", batch)
    orgs = [*unanswered, "h"]
    chunks = [
        {**_chunk_stub("team-a", i, 100 * i), "org": o}
        for i, o in enumerate([o for o in unanswered for _ in range(3)] + ["h", "h"], 1)
    ]
    summary = {**_summary_stub("team-a", 1, 9000), "org": "h"}
    repo, emb = scans(
        {"code_chunks": chunks, "code_summaries": [summary]}, [(o, "team-a") for o in orgs]
    )
    emb.down, emb.down_for = False, set(unanswered)
    passes = _passes_until_every_stub_embeds(repo, emb, len(unanswered) + 2)
    embeds_at = len(unanswered) // 2  # each pass before finds two orgs down
    assert [p[:2] for p in passes[:embeds_at]] == [(0, 0)] * embeds_at
    assert passes[embeds_at][:2] == (2, 1)
    for _chunks, _summaries, calls in passes:
        assert sum(n for o, n in calls.items() if o != "h") <= 4  # two orgs, call and probe
    for _chunks, _summaries, calls in passes[embeds_at + 1 :]:
        assert len(set(calls) - {"h"}) <= 1


def test_a_provider_down_costs_a_pass_one_or_two_orgs_calls(scans: Any) -> None:
    """The provider is down: two orgs no earlier pass set aside say so, and one an earlier
    pass did ends the calls of the orgs set aside after it, so every pass sends a few calls,
    never one per org, and a different org's in turn. Once the provider answers, the next
    pass embeds every org's stub."""
    chunks = [{**_chunk_stub("team-a", i, 100 * i), "org": o} for i, o in enumerate("abcde", 1)]
    repo, emb = scans({"code_chunks": chunks}, [(o, "team-a") for o in "abcde"])
    passes = _passes_until_every_stub_embeds(repo, emb, 6)
    assert [calls for _c, _s, calls in passes] == [
        {"a": 2, "b": 2},
        {"c": 2, "d": 2},
        {"e": 2, "a": 2},
        {"b": 2},
        {"c": 2},
        {"d": 2},
    ]
    assert all(embedded == 0 for embedded, _s, _calls in passes)
    emb.down = False
    ((embedded, _s, calls),) = _passes_until_every_stub_embeds(repo, emb, 1)
    assert embedded == 5 and calls == dict.fromkeys("abcde", 1)
    assert w._org_calls.since == {}


def test_an_org_no_longer_scanned_leaves_the_orgs_set_aside(scans: Any) -> None:
    """Removed from the configuration, switched off or refused, an org is not called again,
    so the orgs kept set aside across passes are only those the passes scan."""
    chunks = [{**_chunk_stub("team-a", 1, 100), "org": "acme"}]
    _repo, emb = scans({"code_chunks": chunks}, [("acme", "team-a"), ("globex", "team-a")])
    emb.down, emb.down_for = False, {"acme"}
    asyncio.run(w.run_pass())
    assert set(w._org_calls.since) == {"acme"}
    scans({"code_chunks": chunks}, [("globex", "team-a")])
    asyncio.run(w.run_pass())
    assert w._org_calls.since == {}


@pytest.fixture
def backfill(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`_backfill_embed` over a repo whose pages are the first three stubs not yet embedded,
    with a provider that leaves unanswered the texts given and answers the rest (and every
    probe), or answers nothing. Returns the exit code, the pages, the embedder and the pass
    row the command recorded."""
    import argparse

    from server.cli import code_backfill

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    recorded: list[dict[str, Any]] = []

    async def record(*_a: Any, **k: Any) -> None:
        recorded.append(k)

    monkeypatch.setattr(code_backfill, "_record_manual_pass", record)
    monkeypatch.setattr(code_backfill, "_compact_after_bulk", nothing)
    monkeypatch.setattr(code_backfill, "connect_code_plane", nothing)
    monkeypatch.setattr(code_backfill, "_republish_counts", nothing)

    def run(texts: list[str], *, unanswered: tuple[str, ...] = (), down: bool = False) -> Any:
        pending = [
            {"org": "acme", "namespace": "team-a", "path": f"src/{i}.py", "chunk_id": str(i)}
            | {"content": t}
            for i, t in enumerate(texts)
        ]
        pages: list[list[str]] = []

        class _Pages(_Repo):
            async def pending_embed_chunks(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
                pages.append([r["content"] for r in pending[:3]])
                assert len(pages) <= len(texts), "the backfill re-read the same page"
                return [dict(r) for r in pending[:3]]

            async def insert_rows(self, table: str, rows: list[Any]) -> None:
                done = {r["path"] for r in rows if r.get("embedding_dim")}
                pending[:] = [r for r in pending if r["path"] not in done]

        emb = _Down(unanswered=unanswered)
        emb.down = down
        monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: emb)
        rc = asyncio.run(
            code_backfill._backfill_embed(_Pages(), "acme", "team-a", argparse.Namespace())
        )
        return rc, pages, emb, recorded[-1]

    return run


def test_the_embed_phase_stops_when_the_provider_is_down(
    backfill: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stubs stay as they are, so without the stop the next page is the same one."""
    rc, pages, emb, row = backfill(["def f0()", "def f1()"], down=True)
    assert rc == 1 and len(pages) == 1 and emb.calls == {"acme": 2}
    assert "did not answer after its retries (HTTP 503) — stopping" in capsys.readouterr().err
    assert row["errors"] == 2 and row["counters"]["provider_unavailable"] == 2


@pytest.mark.parametrize("never", [1, 2])
def test_the_embed_phase_sends_a_text_never_answered_once(
    backfill: Any, capsys: pytest.CaptureFixture[str], never: int
) -> None:
    """Texts the provider never answers lead each page: they are dropped from the later
    pages, which send one call each and embed the rest, and the command stops once only
    they are left."""
    bad = [f"def x{i}()" for i in range(never)]
    rc, pages, emb, row = backfill(
        [*bad, *(f"def f{i}()" for i in range(5))], unanswered=tuple(bad)
    )
    assert rc == 1 and "stalling on texts" in capsys.readouterr().err
    assert pages[-1] == bad
    # The first page's batch, the probe, then each of its texts alone; then one call a page.
    assert emb.calls == {"acme": 2 + 3 + len(pages) - 2}
    assert row["counters"]["embedded"] == 5 and row["counters"]["failed"] == 0
