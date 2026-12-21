"""`loom rechunk --source` against a live ClickHouse. A run over one source leaves its
unchanged documents as they are, embeds only the new windows of the changed ones and
counts and prices them; the namespace's daily spend cap holds it after the page that
crossed it; a window setting stored with `loom settings set` reaches the command; a
rewrite keeps a mirrored copy's access list, a meeting's turn map, its author and its
class; a synced extracted file is cut again and an uploaded one is skipped. Another
source's, and another org's, documents of the same tag are never written.

Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration._sources import seed_source
from tests.unit.embedder_tokens import PricedEmbedder

pytestmark = pytest.mark.usefixtures("ch_target_required")

ROOT = Path(__file__).resolve().parents[2]
NS = "docs"
SOURCE, OTHER = "handbook", "runbooks"
PRICE = 10.0  # USD per 1,000 tokens: a window costs well past the ledger's 6 decimals
_HEADS = (
    "SELECT source_uri, version, revision, actor, agent, user_id, source_class, access_json"
    " FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String}"
    " AND superseded_at IS NULL"
)


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core import pg
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.fixture
def priced(monkeypatch: pytest.MonkeyPatch) -> PricedEmbedder:
    """The serving embedder of this process, at the store's width, priced at `PRICE`."""
    from server.embedding import embedder as served
    from server.observability import cost_accumulator
    from server.settings import settings

    embedder = PricedEmbedder(limit=8192, dim=settings.embedding_dim)
    monkeypatch.setattr(served, "_cached", embedder)
    for table in (
        cost_accumulator.PRICE_PER_1K_TOKENS,
        cost_accumulator._EMBEDDING_PRICE_PER_1K_TOKENS,
    ):
        monkeypatch.setitem(table, embedder.model_name, (PRICE, 0.0))
    return embedder


def _prose(n: int, sentences: int = 12) -> str:
    """Two long sections, which a smaller window cuts otherwise, and two short ones, which
    stay one window each. No two windows hold the same text."""
    long = [
        f"# Part {p}\n\n"
        + " ".join(
            f"Refunds of class {k} in part {p} are issued within {k + n} days."
            for k in range(sentences)
        )
        for p in range(2)
    ]
    short = [f"# Note {p}\n\nShort note {p} of guide {n}." for p in range(2)]
    return "\n\n".join(long + short)


def _code(n: int) -> str:
    return "\n".join(f"def step_{k}(order):\n    return order.total * {k + n}\n" for k in range(6))


async def _source(ch_client: Any, org: str, name: str) -> Any:
    from server.knowledge.store import sources as sources_repo

    seed_source(ch_client, org, NS, name)
    src = await sources_repo.get_source(org, NS, name)
    assert src is not None
    return src


async def _sync(src: Any, docs: dict[str, str], fmt: str = "markdown", **kw: Any) -> None:
    """The documents as the source's sync writes them, each titled by its address and the
    org, so no two runs embed the same input."""
    from server.knowledge.app import source_sync
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.domain.provenance import pipeline_actor

    with pipeline_actor(SYNC_WORKER_ACTOR):
        for n, (uri, text) in enumerate(docs.items()):
            name = f"{src.org} {uri}"
            f = {"id": f"item-{n}", "name": name, "modifiedTime": "2026-01-01T00:00:00Z"}
            assert await source_sync.write_document(src, f, uri, text, ingested_format=fmt, **kw)


async def _heads(ch: Any, org: str, ns: str = NS) -> dict[str, dict[str, Any]]:
    from server.core.ch import own_write_reads

    with own_write_reads():
        rows = await ch.query_all(_HEADS, params={"org": org, "ns": ns})
    return {r["source_uri"]: dict(r) for r in rows}


async def _live_chunks(ch: Any, org: str, ns: str, uri: str) -> list[str]:
    from server.core.ch import own_write_reads
    from server.knowledge.domain.live_chunks import live_chunk_sql

    with own_write_reads():
        rows = await ch.query_all(
            "SELECT content FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
            f" AND source_uri = {{uri:String}} AND {live_chunk_sql(namespace='ns')}"
            " ORDER BY chunk_idx",
            params={"org": org, "ns": ns, "uri": uri},
        )
    return [str(r["content"]) for r in rows]


def _versions(heads: dict[str, dict[str, Any]]) -> dict[str, int]:
    return {uri: int(h["version"]) for uri, h in heads.items()}


async def test_rechunk_reuse_and_counts(
    ch: Any, ch_client: Any, priced: PricedEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run over an unchanged source embeds or writes, when a smaller prose
    window re-embeds a window that kept its input or touches the code documents, when the
    counts, the cost or the duration are not the run's, when the spend cap does not hold
    the run after the page that crossed it, or when another source's or another org's
    documents of the same tag are written."""
    from server.cli.ops import rechunk_documents
    from server.observability import budget
    from server.settings import settings

    org, elsewhere = unique_org("rechunk-source"), unique_org("rechunk-other-org")
    src = await _source(ch_client, org, SOURCE)
    prose = {f"guides/{n}.md": _prose(n) for n in range(4)}
    code = {f"code/step-{n}.py": _code(n) for n in range(2)}
    await _sync(src, prose)
    await _sync(src, code, "text")
    await _sync(
        await _source(ch_client, org, OTHER), {f"ops/{n}.md": _prose(9 + n) for n in range(2)}
    )
    await _sync(await _source(ch_client, elsewhere, SOURCE), {"guides/0.md": _prose(0)})
    before, apart = await _heads(ch, org), await _heads(ch, elsewhere)
    priced.calls.clear()

    same = await rechunk_documents(org, NS, source=SOURCE, dry_run=False)
    assert (same.documents, same.unchanged, same.rewritten, same.failed) == (6, 6, 0, [])
    assert priced.calls == [] and same.classes == {}
    assert await _heads(ch, org) == before

    monkeypatch.setattr(settings, "knowledge_window_tokens_prose", 240)
    cut = await rechunk_documents(org, NS, source=SOURCE, dry_run=False)
    assert (cut.unchanged, cut.rewritten, cut.failed, cut.exit_code()) == (2, 4, [], 0)
    assert list(cut.classes) == ["prose"], "a code document was rewritten"
    sent = priced.sent()
    counted = cut.classes["prose"]
    assert counted.documents == 4 and counted.re_embedded == len(sent) > 0
    assert counted.reused >= 8, "the short sections' windows were embedded again"
    assert counted.windows == counted.re_embedded + counted.reused
    tokens = sum(map(priced.count_tokens, sent))
    assert counted.cost_usd == pytest.approx(PRICE * tokens / 1000)
    assert not counted.cost_estimated and cut.duration_s > 0
    after = await _heads(ch, org)
    for uri in prose:
        assert after[uri]["revision"] == before[uri]["revision"] + 1, uri
        prior, now = before[uri], after[uri]
        assert [now[k] for k in ("actor", "agent", "user_id", "source_class")] == [
            prior[k] for k in ("actor", "agent", "user_id", "source_class")
        ], uri

    # The cap sits one token's price past what the namespace spent: the first page that
    # spends crosses it, and no page after it is read.
    spent = (await budget.budget_snapshot(org, NS, serve="uncached")).spent
    assert spent > 0, "the run's spend did not reach the ledger"
    monkeypatch.setattr(settings, "default_daily_cost_cap_usd", spent + PRICE / 1000)
    monkeypatch.setattr(settings, "knowledge_window_tokens_prose", 200)
    held = await rechunk_documents(org, NS, source=SOURCE, dry_run=False, page_size=1)
    assert (held.held_at_cap, held.exit_code(), held.rewritten) == (True, 3, 1)
    assert held.documents < 6
    rewritten = {
        u for u, h in (await _heads(ch, org)).items() if h["version"] != after[u]["version"]
    }
    assert len(rewritten) == 1 and rewritten <= set(prose)

    final = await _heads(ch, org)
    assert {u: final[u]["version"] for u in before if u.startswith("ops/")} == {
        u: before[u]["version"] for u in before if u.startswith("ops/")
    }
    assert _versions(await _heads(ch, elsewhere)) == _versions(apart)


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "server.cli", *args],
        cwd=ROOT,
        env=os.environ,
        capture_output=True,
        text=True,
        timeout=300,
    )


async def test_settings_then_rechunk_one_source(ch: Any, ch_client: Any) -> None:
    """Fails when `loom rechunk --source --apply` run after `loom settings set` of the
    prose window does not cut that source's documents by it, prints no table or duration,
    writes another source's documents, or changes a rewritten document's author or class."""
    org = unique_org("rechunk-cli")
    await _sync(
        await _source(ch_client, org, SOURCE),
        {f"guides/{n}.md": _prose(n, 30) for n in range(2)},
    )
    await _sync(
        await _source(ch_client, org, OTHER),
        {f"ops/{n}.md": _prose(5 + n, 30) for n in range(2)},
    )
    before = await _heads(ch, org)

    made = await asyncio.to_thread(_cli, "settings", "set", "knowledge_window_tokens_prose", "200")
    assert made.returncode == 0, made.stdout[-400:] + made.stderr[-400:]
    try:
        scope = ["--org", org, "--namespace", NS, "--source", SOURCE]
        ran = await asyncio.to_thread(_cli, "rechunk", *scope, "--apply")
    finally:
        reset = await asyncio.to_thread(_cli, "settings", "reset", "knowledge_window_tokens_prose")
    assert reset.returncode == 0, reset.stderr[-400:]
    assert ran.returncode == 0, ran.stdout[-400:] + ran.stderr[-400:]
    assert "class        documents  windows  re-embedded  reused  cost_usd" in ran.stdout
    assert "\ntook " in ran.stdout, ran.stdout
    assert f"re-chunked source {SOURCE} of {org}/{NS}: 2 document(s), 0 unchanged" in ran.stdout

    after = await _heads(ch, org)
    for uri, prior in before.items():
        now = after[uri]
        if uri.startswith("ops/"):
            assert now["version"] == prior["version"], uri
            continue
        assert now["revision"] == prior["revision"] + 1, uri
        assert [now[k] for k in ("actor", "agent", "user_id", "source_class")] == [
            prior[k] for k in ("actor", "agent", "user_id", "source_class")
        ], uri


def _meeting(text: str) -> Any:
    """The turn map of a meeting whose turns are `text`'s paragraphs."""
    from server.knowledge.domain.discussion import Turn, TurnMap

    turns, at = [], 0
    for n, paragraph in enumerate(text.split("\n\n")):
        end = at + len(paragraph)
        turns.append(
            Turn(
                turn_id=n + 1,
                speaker=paragraph.split(":", 1)[0],
                speaker_ref=-1,
                offset_start_ms=None,
                offset_end_ms=None,
                said_at=None,
                char_start=at,
                char_end=end,
                permalink="",
                asr_confidence=None,
            )
        )
        at = end + 2
    return TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=None,
        time_precision="section",
        recording_start=None,
        recording_link="",
        topic="Weekly",
        participants=(),
        turns=tuple(turns),
        low_confidence=(),
        confidence_available=False,
    )


async def test_rechunk_keeps_access_and_turns(
    ch: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a re-chunk of a mirrored source writes outside its mirror or changes its
    copy's access list, or when a meeting's new revision loses its turn map or cuts a
    window inside a turn."""
    from server.cli.ops import rechunk_documents
    from server.knowledge.domain.access_list import AccessList
    from server.knowledge.store import discussion_turns
    from server.settings import settings
    from tests.integration import _mirrored_copy

    org = unique_org("rechunk-keeps")
    access = AccessList(emails=("ana@example.com",), domains=("example.com",))
    copy = await _mirrored_copy.install(org, NS, "The retention plan. " * 40, access)
    mirrored = await rechunk_documents(org, NS, source="mirrored", dry_run=False)
    assert (mirrored.home, mirrored.rewritten, mirrored.failed) == (copy.mirror, 1, [])
    [kept] = (await _heads(ch, org, copy.mirror)).values()
    assert kept["access_json"] == copy.row["access_json"]
    assert kept["version"] > copy.row["version"]
    assert await _heads(ch, org) == {}, "the re-chunk wrote outside the mirror"

    talk = "\n\n".join(
        f"{'Ana' if n % 2 else 'Ben'}: Item {n} of the plan is settled for {org}."
        for n in range(12)
    )
    turns = _meeting(talk)
    await _sync(
        await _source(ch_client, org, SOURCE),
        {"meetings/weekly": talk},
        "transcript",
        turn_map=turns,
    )
    [before] = (await _heads(ch, org)).values()
    monkeypatch.setattr(settings, "knowledge_window_tokens_transcript", 64)
    done = await rechunk_documents(org, NS, source=SOURCE, dry_run=False)
    assert (done.rewritten, done.failed, list(done.classes)) == (1, [], ["transcript"])
    revision = int(before["revision"]) + 1
    maps = await discussion_turns.turn_maps(org, NS, [("meetings/weekly", revision)])
    assert maps[("meetings/weekly", revision)].turns == turns.turns
    windows = await _live_chunks(ch, org, NS, "meetings/weekly")
    assert len(windows) > 1 and all(w.startswith(("Ana:", "Ben:")) for w in windows), windows


async def _uploaded(org: str, uri: str) -> None:
    """A document `knowledge.ingest` published from an uploaded file, tagged as the
    source's: its row names the file's extraction artifact."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.store import pg_documents
    from tests.integration import _mirrored_copy

    row = await _mirrored_copy.document(
        org, NS, uri, "The slide deck. " * 40, title="Deck", tags=(f"source:{SOURCE}",)
    )
    ingested = {**row, "version": row["version"] + 1, "artifact_sha256": "a" * 64}
    if pg.enabled():
        await pg_documents.commit([ingested], over={uri: row["version"]}, targets={uri: 1})
    else:
        await get_client().insert("loom.documents", [ingested])


async def test_rechunk_source_rewindows_extracted_file(
    ch: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a file the source's sync extracted is not cut again by a smaller window,
    or when a file `knowledge.ingest` stored from an upload is written as text or not
    named as skipped."""
    from server.cli.ops import rechunk_documents
    from server.settings import settings

    org = unique_org("rechunk-files")
    src = await _source(ch_client, org, SOURCE)
    await _sync(src, {"decks/plan.pdf": _prose(0, 30)}, "pdf")
    await _uploaded(org, "decks/upload.pdf")
    before = await _heads(ch, org)
    windows = await _live_chunks(ch, org, NS, "decks/plan.pdf")

    monkeypatch.setattr(settings, "knowledge_window_tokens_prose", 64)
    done = await rechunk_documents(org, NS, source=SOURCE, dry_run=False)
    assert (done.documents, done.rewritten, done.failed) == (2, 1, [])
    assert done.skipped_uploads == ["decks/upload.pdf"]
    after = await _heads(ch, org)
    assert after["decks/plan.pdf"]["revision"] == before["decks/plan.pdf"]["revision"] + 1
    assert after["decks/upload.pdf"] == before["decks/upload.pdf"]
    assert len(await _live_chunks(ch, org, NS, "decks/plan.pdf")) > len(windows)
