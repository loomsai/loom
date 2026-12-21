"""A provider's refusal of the credentials leaves the refused org's stubs as they are,
with no attempt spent, while the other orgs' groups of the pass embed: charging each
stub an attempt would mark them all failed by the attempt cap, and recovery never fills
a failed row once the key is fixed."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.workers import embed_recovery as w
from server.embedding.outage import Outage
from server.llm import customer
from server.settings import settings
from tests.unit.test_code_embed_credentials import _gemini_compatible_bad_key, _status
from tests.unit.test_code_embed_recovery_reuse import _Repo


class _RefusesOrg:
    """Embeds every org's texts but `refused`'s, whose calls get `answer`: a status, or
    the error itself."""

    def __init__(self, refused: str, answer: int | Exception) -> None:
        self.refused, self.answer = refused, answer
        self.calls: dict[str, int] = {}

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        org = customer.current()
        self.calls[org] = self.calls.get(org, 0) + 1
        if org == self.refused:
            raise self.answer if isinstance(self.answer, Exception) else _status(self.answer)
        return [[0.5, 0.5] for _ in texts]


def _stub(org: str, i: int) -> dict[str, Any]:
    return {"org": org, "namespace": "code-ns", "context_text": f"def f{i}()", "embed_attempts": 0}


def _pass(embedder: Any) -> tuple[_Repo, w.CodeEmbedRecoveryResult]:
    return asyncio.run(_pass_in_loop(embedder))


async def _pass_in_loop(embedder: Any) -> tuple[_Repo, w.CodeEmbedRecoveryResult]:
    repo, result = _Repo(), w.CodeEmbedRecoveryResult()
    rows = [_stub("acme", i) for i in range(4)] + [_stub("other", i) for i in range(2)]
    await w._embed_rows(
        repo,
        "code_chunks",
        rows,
        embedder,
        text_of=lambda r: str(r["context_text"]),
        max_attempts=5,
        result=result,
        calls=w.OrgCalls(),
        refused=[],
    )
    return repo, result


def test_a_refused_org_keeps_its_stubs_and_the_others_embed(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)  # two groups for acme
    emb = _RefusesOrg("acme", 401)
    repo, result = _pass(emb)
    assert {r["org"] for r in repo.written} == {"other"}  # no acme row, no attempt spent
    assert all(r.get("embedding") == [0.5, 0.5] for r in repo.written)
    assert emb.calls["acme"] == 1  # its second group is not sent this pass
    assert result.credentials_refused == 4 and result.failed == 0 and result.poisoned == 0


@pytest.mark.parametrize(
    ("answer", "label"),
    [(401, "HTTP 401 invalid_api_key"), (_gemini_compatible_bad_key(), "HTTP 400 API_KEY_INVALID")],
)
def test_the_refusal_names_no_key_text(answer: int | Exception, label: str) -> None:
    with pytest.raises(w.CredentialsRefused) as got:
        asyncio.run(w._vectors_for(_RefusesOrg("", answer), ["def f(): pass"], Outage()))
    assert str(got.value) == label


def test_another_provider_error_is_still_each_texts_failure() -> None:
    emb = _RefusesOrg("", 500)
    vectors, failures = asyncio.run(
        w._vectors_for(emb, ["def f(): pass", "class A: ..."], Outage())
    )
    assert vectors == {} and set(failures) == {0, 1}
    assert emb.calls[""] == 3  # the batch, then each text


def test_the_refused_group_is_a_failed_leg_of_the_pass(monkeypatch) -> None:
    from server.workers import pass_context

    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)

    async def run() -> pass_context.PassContext:
        with pass_context.ensure_pass("code_embed_recovery") as ctx:
            await _pass_in_loop(_RefusesOrg("acme", 401))
            return ctx

    ctx = asyncio.run(run())
    assert ctx.count == 1  # one leg for the org, not one per group
    assert ctx.first() == ("embed:acme", "CredentialsRefused", "HTTP 401 invalid_api_key")


def test_the_embed_phase_stops_on_a_refused_key(monkeypatch, capsys) -> None:
    """The org's rows stay as they are, so without the stop the next page is the same one."""
    import argparse

    from server.cli import code_backfill

    pages: list[int] = []

    class _Repo:
        async def pending_embed_chunks(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            pages.append(1)
            assert len(pages) < 3, "the backfill re-read the same page"
            return [{"org": "acme", "namespace": "code-a", "content": "def f(): pass"}]

        def tombstone_of(self, table: str, live: dict[str, Any]) -> dict[str, Any]:
            return dict(live)

        async def insert_rows(self, table: str, rows: list[Any]) -> None:
            return None

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    recorded: list[dict[str, Any]] = []

    async def record(*_a: Any, **k: Any) -> None:
        recorded.append(k)

    emb = _RefusesOrg("acme", 401)
    emb.model_name = "m"
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: emb)
    monkeypatch.setattr(code_backfill, "_record_manual_pass", record)
    monkeypatch.setattr(code_backfill, "_compact_after_bulk", nothing)
    monkeypatch.setattr(code_backfill, "connect_code_plane", nothing)
    monkeypatch.setattr(code_backfill, "_republish_counts", nothing)
    rc = asyncio.run(code_backfill._backfill_embed(_Repo(), "acme", "code-a", argparse.Namespace()))
    assert rc == 1 and pages == [1]
    assert "refused the credentials (HTTP 401 invalid_api_key)" in capsys.readouterr().err
    assert recorded[0]["errors"] == 1 and recorded[0]["counters"]["credentials_refused"] == 1


@pytest.mark.parametrize(("full_scan_s", "wait_s"), [(3600, 3600), (0, 1800)])
def test_a_refused_orgs_repositories_wait_and_its_release_scans_from_zero(
    monkeypatch, full_scan_s, wait_s
) -> None:
    """Its stubs stay where the version-ordered scan reads first: scanned every pass,
    they would fill the page and starve the other orgs, with every pass a full scan too.
    The pass that asks it again reads from version 0: the watermark moved past them."""
    from server.code.store import index as code_index
    from tests.unit.clock_fake import ManualClock

    passes: list[tuple[list[tuple[str, str]], bool]] = []
    refuse = {"acme"}
    clock = ManualClock(t=10_000.0)

    async def recover(
        table: str,
        repos: list[tuple[str, str]],
        repo: Any,
        embedder: Any,
        max_attempts: int,
        result: w.CodeEmbedRecoveryResult,
        **k: Any,
    ) -> int:
        if table == "code_chunks":
            passes.append((repos, k["from_zero"]))
        result.key_refused.update({o: "HTTP 401" for o, _ns in repos if o in refuse})
        return 0

    class _Counts:
        async def published_chunks_behind(self, org: str, ns: str) -> bool:
            return False

    configured = [SimpleNamespace(org=o, namespace=f"code-{o}") for o in ("acme", "beta")]
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: configured)
    monkeypatch.setattr(w, "_recover_table", recover)
    monkeypatch.setattr(code_index, "CodeRepo", _Counts)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: object())
    monkeypatch.setattr(w, "_unpublished", set())
    monkeypatch.setattr(w, "_watermark", {})
    monkeypatch.setattr(w, "_key_refused_since", {})
    # a full scan ran at the second pass, so none is due again before the release
    monkeypatch.setattr(w, "_full_scan_at", clock.t + 60)
    monkeypatch.setattr(w, "time", clock)
    monkeypatch.setattr(settings, "code_embed_recovery_full_scan_seconds", full_scan_s)
    both = [("acme", "code-acme"), ("beta", "code-beta")]
    full = full_scan_s == 0  # every pass is a full scan

    def one_pass(after: float) -> tuple[list[tuple[str, str]], bool]:
        clock.advance(after)
        asyncio.run(w._run(w.CodeEmbedRecoveryResult()))
        return passes[-1]

    assert one_pass(30) == (both, full)  # refused here
    assert one_pass(30) == ([("beta", "code-beta")], full)
    refuse.clear()  # the key is fixed
    assert one_pass(wait_s - 31) == ([("beta", "code-beta")], full)
    assert one_pass(1) == (both, True)  # released: from version 0


def test_a_refused_org_still_lands_its_copied_vectors(monkeypatch) -> None:
    from server.code.domain.index import repos
    from tests.unit.test_code_embed_recovery_reuse import _stub as _reuse_stub

    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)  # both arms: two groups
    monkeypatch.setattr(
        repos,
        "repo_for_namespace",
        lambda org, ns: SimpleNamespace(embed_reuse_from="code-main"),
    )
    rows = [
        _reuse_stub("code-rel", "h1", "a.py def f"),  # copied from code-main
        _reuse_stub("code-rel", "hx", "a.py def x"),  # sent: refused
        _reuse_stub("code-rel", "h2", "a.py def g"),  # copied; the org is refused already
        _reuse_stub("code-rel", "hy", "a.py def y"),  # not sent
    ]
    repo, result = _Repo(), w.CodeEmbedRecoveryResult()
    emb = _RefusesOrg("acme", 401)
    asyncio.run(
        w._embed_rows(
            repo,
            "code_chunks",
            rows,
            emb,
            text_of=lambda r: str(r["context_text"]),
            max_attempts=5,
            result=result,
            calls=w.OrgCalls(),
            refused=[],
        )
    )
    assert sorted(r["content_hash"] for r in repo.written) == ["h1", "h2"]
    assert emb.calls == {"acme": 1} and result.credentials_refused == 2


def test_a_403_stays_each_texts_failure_with_no_key_text() -> None:
    """A proxy can answer 403 to one text's content: parking the org on it would stall
    it for good, so the text is charged, as any provider error is."""
    emb = _RefusesOrg("", 403)
    vectors, failures = asyncio.run(
        w._vectors_for(emb, ["def f(): pass", "class A: ..."], Outage())
    )
    assert vectors == {} and failures == {
        0: "HTTP 403 invalid_api_key",
        1: "HTTP 403 invalid_api_key",
    }
    assert emb.calls[""] == 3


def test_an_org_refused_on_chunks_sends_nothing_for_its_summaries() -> None:
    emb, result = _RefusesOrg("acme", 401), w.CodeEmbedRecoveryResult()
    for table in ("code_chunks", "code_summaries"):
        asyncio.run(
            w._embed_rows(
                _Repo(),
                table,
                [_stub("acme", 0)],
                emb,
                text_of=lambda r: str(r["context_text"]),
                max_attempts=5,
                result=result,
                calls=w.OrgCalls(),
                refused=[],
            )
        )
    assert emb.calls == {"acme": 1} and result.credentials_refused == 2


def test_orgs_refused_at_different_times_are_released_together(monkeypatch) -> None:
    """One scan from version 0 per interval, however many orgs were refused."""
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=5000.0)
    monkeypatch.setattr(w, "time", clock)
    monkeypatch.setattr(settings, "code_embed_recovery_full_scan_seconds", 1800)
    monkeypatch.setattr(w, "_key_refused_since", {"acme": 5000.0, "beta": 6000.0})
    clock.advance(1799)
    assert w._release_key_refused() == ({"acme", "beta"}, False)
    clock.advance(1)
    assert w._release_key_refused() == (set(), True)
    assert w._key_refused_since == {}
