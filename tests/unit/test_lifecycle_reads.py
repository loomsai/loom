"""The archives a search reads and applies: a card counts only where it was written for
the live source of its name, a replacement only where the caller reaches its namespace,
a mirrored copy falls under its source by the id its stored address ends in, an archive
holds from its date on, and `knowledge.search` labels its page, leaves archived hits out
before the rerank, ranks them lower after it, reads every namespace in one pass to do
either, and serves `include` when the read failed or found more cards than it may
return."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.identity.app import namespace_lifecycle
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import hit_documents, hit_marks, lifecycle
from server.knowledge.app import knowledge_search as app
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import lifecycle as domain
from server.knowledge.domain.sources import KnowledgeSource
from server.memory.app import rerank as rerank_mod
from server.observability import degradations
from server.settings import settings

ORG, NS, PUBLIC = "acme", "ns-a", "ns-pub"
ON = date(2026, 1, 31)
WRITTEN = datetime(2031, 2, 1, 9, 0, 0)
# Saved before the unit default replaces it with a read of nothing.
REAL_READ = lifecycle.read


def _source(name: str, source_id: str, namespace: str = NS) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG, namespace=namespace, name=name, kind="gdrive", source_id=source_id
    )


def _card(name: str, source_id: str, **columns: Any) -> dict[str, Any]:
    row = {"archived_on": None, "preferred_sources": [], "authority": "unrated"} | columns
    return {"namespace": NS, "card_key": name, "source_id": source_id, **row}


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The live sources, the cards and the namespace rows `lifecycles` reads, and the
    namespaces the caller does not reach."""
    held: dict[str, Any] = {
        "live": [_source("old-wiki", "s_2"), _source("new-wiki", "s_3")],
        "cards": [
            # an earlier source of the name, removed by a build that kept the archive
            _card("old-wiki", "s_1", archived_on=date(2025, 1, 1), authority="primary"),
            _card(
                "old-wiki",
                "s_2",
                archived_on=ON,
                preferred_sources=["new-wiki", "ns-b/handbook"],
                authority="corroborating",
            ),
            _card("new-wiki", "s_3", authority="primary"),
        ],
        "rows": {NS: {"namespace": NS, "archived_down_rank_factor": 0.25}},
        "unreached": {"ns-b"},
    }

    async def live(org: str, names: list[str]) -> dict[tuple[str, str], str]:
        return {(s.namespace, s.name): s.source_id for s in held["live"] if s.namespace in names}

    async def cards(org: str, names: list[str], *, limit: int) -> list[dict[str, Any]]:
        return [c for c in held["cards"] if c["namespace"] in names][:limit]

    async def rows(org: str, names: list[str]) -> dict[str, dict[str, Any]]:
        return {n: r for n, r in held["rows"].items() if n in names}

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        return namespace not in held["unreached"]

    monkeypatch.setattr(lifecycle.coverage_sources, "live_sources", live)
    monkeypatch.setattr(lifecycle.catalog_store, "card_lifecycles", cards)
    monkeypatch.setattr(namespace_lifecycle, "lifecycle_rows", rows)
    monkeypatch.setattr(namespace_lifecycle.authz, "row_reach", row_reach)
    return held


async def test_a_card_counts_only_for_the_live_source_of_its_name(reads: dict[str, Any]) -> None:
    lmap = await lifecycle.lifecycles(ORG, [NS], namespace_lifecycle.reach_of(ORG))
    archive = lmap.sources[(NS, "old-wiki")]
    assert (archive.archived_on, archive.preferred) == (ON, ("ns-a/new-wiki",))
    assert (archive.factor, archive.own_factor) == (0.25, True)
    assert set(lmap.source_ids) == {"s_2"}  # not the removed source's s_1
    assert lmap.authority(NS, "old-wiki") == "corroborating"
    assert lmap.authority(NS, "new-wiki") == "primary"
    assert (NS, "new-wiki") not in lmap.sources


async def test_a_replacement_shows_once_its_namespace_is_reached(reads: dict[str, Any]) -> None:
    reads["unreached"] = set()
    lmap = await lifecycle.lifecycles(ORG, [NS], namespace_lifecycle.reach_of(ORG))
    assert lmap.sources[(NS, "old-wiki")].preferred == ("ns-a/new-wiki", "ns-b/handbook")


async def test_a_namespace_archive_names_the_namespaces_reached(reads: dict[str, Any]) -> None:
    reads["rows"][NS] |= {"archived_on": ON, "preferred_namespaces": ["ns-b", "ns-c"]}
    lmap = await lifecycle.lifecycles(ORG, [NS], namespace_lifecycle.reach_of(ORG))
    assert lmap.namespaces[NS].preferred == ("ns-c",)
    assert lmap.archive_of(NS, ["source:new-wiki"]) == lmap.namespaces[NS]


def _hit(uri: str, score: float, *tags: str) -> Any:
    from server.knowledge.api.models_knowledge import _SearchHit

    hit = _SearchHit(
        source_uri=uri,
        chunk_idx=0,
        content="",
        tags=list(tags),
        distance=0.5,
        similarity=0.5,
        namespace=NS,
        score=score,
    )
    return hit


async def test_a_mirrored_copy_falls_under_its_source_by_its_stored_id(
    reads: dict[str, Any],
) -> None:
    lmap = await lifecycle.lifecycles(ORG, [NS], namespace_lifecycle.reach_of(ORG))
    copy = _hit("drive:doc", 0.5)
    copy._stored_at = ("mirror-1", "drive:doc#s_2")
    assert lifecycle.archive_for(copy, lmap) == lmap.sources[(NS, "old-wiki")]
    other = _hit("drive:doc", 0.5)
    other._stored_at = ("mirror-1", "drive:doc#s_3")
    assert lifecycle.archive_for(other, lmap) is None


@pytest.mark.parametrize(
    ("now", "status"),
    [
        (datetime(2026, 1, 30, 23, 59, tzinfo=UTC), "current"),
        (datetime(2026, 1, 31, tzinfo=UTC), "archived"),
    ],
    ids=["the_day_before", "on_the_day"],
)
async def test_an_archive_holds_from_its_date_on(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch, now: datetime, status: str
) -> None:
    monkeypatch.setattr(lifecycle, "utc_now", lambda: now)
    reads["rows"][NS] |= {"archived_on": ON}
    reach = namespace_lifecycle.reach_of(ORG)
    lmap = await lifecycle.lifecycles(ORG, [NS], reach)
    held = status == "archived"
    assert ((NS, "old-wiki") in lmap.sources, NS in lmap.namespaces) == (held, held)
    assert lmap.authority(NS, "old-wiki") == "corroborating"  # the grade holds either way
    card = await lifecycle.card_lifecycle(NS, reads["cards"][1], reach)
    # the card answers the date it holds from either way
    assert card is not None and (card.status, card.archived_on) == (status, ON)


async def test_a_failed_read_is_noted_and_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(lifecycle, "lifecycles", fails)
    degradations.begin()
    assert await REAL_READ(ORG, [_hit("a", 0.5)], namespace_lifecycle.reach_of(ORG)) is None
    assert degradations.current() == ["knowledge.search: lifecycle_unread (RuntimeError)"]


async def test_cards_past_the_bound_fail_the_read(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read that finds more cards than it may return labels and grades by
    the ones it returned, rather than failing, noted, so the search serves `include`."""
    monkeypatch.setattr(lifecycle, "CARD_READ_ROWS", len(reads["cards"]) - 1)
    reach = namespace_lifecycle.reach_of(ORG)
    with pytest.raises(lifecycle.CardsOverBound):
        await lifecycle.lifecycles(ORG, [NS], reach)
    degradations.begin()
    assert await REAL_READ(ORG, [_hit("a", 0.5)], reach) is None
    assert degradations.current() == ["knowledge.search: lifecycle_unread (CardsOverBound)"]
    monkeypatch.setattr(lifecycle, "CARD_READ_ROWS", len(reads["cards"]))
    assert (NS, "old-wiki") in (await lifecycle.lifecycles(ORG, [NS], reach)).sources


# ---- knowledge.search


def _chunk(uri: str, score: float, *tags: str, namespace: str = NS) -> ChunkHit:
    return ChunkHit(
        namespace, uri, 0, f"Text of {uri}", list(tags), 0.5, score=score, ingested_at=WRITTEN
    )


def _chunks() -> list[ChunkHit]:
    return [
        _chunk("old/a", 1.0, "source:old-wiki"),
        _chunk("new/b", 0.2, "source:new-wiki"),
        _chunk("new/c", 0.15, "source:new-wiki"),
        _chunk("new/d", 0.09, "source:new-wiki"),
    ]


async def _search(
    monkeypatch: pytest.MonkeyPatch,
    lmap: domain.LifecycleMap | None,
    reranker: str = "",
    chunks: list[ChunkHit] | None = None,
    *,
    search: Callable[[list[str]], Awaitable[list[tuple[str, list[ChunkHit]]]]] | None = None,
    namespaces: tuple[str, ...] = (NS,),
    gaps: bool = False,
    **fields: Any,
) -> KnowledgeSearchOutput:
    """`knowledge.search` over `chunks` as one ranked pass, or over `search`, one pass per
    call, as the private-first passes read it; with `gaps`, judging a miss as served."""
    embedder = SimpleNamespace(model_name="fake", embed=AsyncMock(return_value=[1.0]))
    monkeypatch.setattr(app, "get_embedder", lambda: embedder)
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: reranker)
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: search)
    if search is None:
        ranked = [(NS, chunks if chunks is not None else _chunks())]
        monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=ranked))
    if not gaps:
        monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)
    monkeypatch.setattr(hit_documents.documents, "page_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(hit_marks, "read", AsyncMock(return_value=hit_marks.ServedPage({}, {})))
    read = AsyncMock(return_value=lmap)
    monkeypatch.setattr(lifecycle, "read", read)
    degradations.begin()
    request = app.SearchRequest(
        KnowledgeSearchInput(org=ORG, namespace=NS, query="lamp", top_k=20, **fields),
        namespaces,
        (),
    )
    output = (await app.run_checked_search(request, ReadPlan(ORG))).output
    output.coverage = app._covered(request.input, output)
    return output


def _map(factor: float = 0.1) -> domain.LifecycleMap:
    held = domain.Archive(ON, ("ns-a/new-wiki",), factor, own_factor=True)
    return domain.LifecycleMap(sources={(NS, "old-wiki"): held})


def _uris(out: KnowledgeSearchOutput) -> list[str]:
    return [h.source_uri for h in out.results]


async def test_the_default_labels_the_page_and_keeps_the_rank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _search(monkeypatch, _map())
    assert _uris(out) == ["old/a", "new/b", "new/c", "new/d"]
    first, second = out.results[0].use_guidance, out.results[1].use_guidance
    assert first is not None and second is not None
    assert first.lifecycle.status == "archived" and "source_archived" in first.reasons
    assert (first.lifecycle.archived_on, first.lifecycle.preferred) == (ON, ["ns-a/new-wiki"])
    assert second.lifecycle.status == "current" and "source_archived" not in second.reasons
    assert out.applied == [] and "applied" not in out.model_dump()
    assert out.coverage is not None and out.coverage.trimmed == {}


async def test_exclude_archived_leaves_them_out_and_counts_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    included = await _search(monkeypatch, _map())
    out = await _search(monkeypatch, _map(), lifecycle="exclude_archived")
    assert _uris(out) == ["new/b", "new/c", "new/d"]
    assert out.coverage is not None and included.coverage is not None
    assert out.coverage.trimmed == {"archived": 1}
    assert out.coverage.complete == included.coverage.complete


async def test_archived_hits_left_out_are_no_knowledge_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a search whose only hits were archived and left out records a knowledge
    gap, as if nothing stored matched the query."""
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    recorded: list[str] = []
    monkeypatch.setattr(app.gaps_app, "record_miss", lambda **kw: recorded.append(kw["query"]))
    archived = [_chunk("old/a", 1.0, "source:old-wiki")]
    out = await _search(
        monkeypatch, _map(), chunks=archived, gaps=True, lifecycle="exclude_archived"
    )
    assert out.results == [] and not out._missed and recorded == []
    empty = await _search(monkeypatch, _map(), chunks=[], gaps=True, lifecycle="exclude_archived")
    assert empty._missed and recorded == ["lamp"]  # nothing stored matched


async def test_exclude_archived_leaves_an_archived_hit_out_before_the_rerank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passed: list[str] = []

    async def recorded(**kw: Any) -> list[Any]:
        passed.extend(candidate.content_excerpt for candidate in kw["candidates"])
        return list(reversed(kw["candidates"]))

    monkeypatch.setattr(rerank_mod, "rerank", recorded)
    monkeypatch.setattr(settings, "knowledge_search_rerank_top", 30)
    out = await _search(monkeypatch, _map(), "builtin:openai", lifecycle="exclude_archived")
    # the reranker is asked of the three others and never sees old/a
    assert len(passed) == 3 and not any("old/a" in excerpt for excerpt in passed)
    assert out.reranked_by == "builtin:openai"
    assert _uris(out) == ["new/d", "new/c", "new/b"]


@pytest.mark.parametrize("option", ["exclude_archived", "down_rank"])
async def test_an_archived_private_hit_does_not_end_the_search_before_the_public_pass(
    monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    """The private namespace's one close hit is archived, and its replacement is in a
    public namespace: a search that leaves archived hits out or ranks them lower reads
    both in one pass, where the default stops after the private one."""
    held = {
        NS: [_chunk("old/a", 1.0, "source:old-wiki")],
        PUBLIC: [_chunk("handbook/b", 0.4, "source:handbook", namespace=PUBLIC)],
    }
    passes: list[list[str]] = []

    async def search(names: list[str]) -> list[tuple[str, list[ChunkHit]]]:
        passes.append(names)
        return [(name, held[name]) for name in names]

    visibility = AsyncMock(return_value={NS: "private", PUBLIC: "public"})
    monkeypatch.setattr(app.namespace_visibility, "visibility_map", visibility)
    both = (NS, PUBLIC)
    included = await _search(monkeypatch, _map(), search=search, namespaces=both)
    assert passes == [[NS]] and _uris(included) == ["old/a"]
    passes.clear()
    out = await _search(monkeypatch, _map(), search=search, namespaces=both, lifecycle=option)
    assert passes == [[NS, PUBLIC]]
    if option == "exclude_archived":
        assert _uris(out) == ["handbook/b"]
        assert out.coverage is not None and out.coverage.trimmed == {"archived": 1}
    else:  # 1.0 times 0.1 ranks below the public hit's 0.4
        assert _uris(out) == ["handbook/b", "old/a"]


async def test_a_reranker_cannot_lift_an_archived_hit_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def archived_first(**kw: Any) -> list[Any]:
        b, c, a, d = kw["candidates"]  # the fused order
        return [a, b, c, d]

    monkeypatch.setattr(rerank_mod, "rerank", archived_first)
    monkeypatch.setattr(settings, "knowledge_search_rerank_top", 30)
    chunks = [
        _chunk("old/a", 0.15, "source:old-wiki"),
        _chunk("new/b", 1.0, "source:new-wiki"),
        _chunk("new/c", 0.2, "source:new-wiki"),
        _chunk("new/d", 0.09, "source:new-wiki"),
    ]
    out = await _search(monkeypatch, _map(0.1), "builtin:openai", chunks, lifecycle="down_rank")
    # reranked a, b, c, d: the places score 1.0, 0.2, 0.15, 0.09; `a` serves 0.1
    assert _uris(out) == ["new/b", "new/c", "old/a", "new/d"]
    assert out.reranked_by == "builtin:openai"
    assert [(a.served, a.setting) for a in out.applied] == [(0.1, domain.NAMESPACE_FACTOR)]
    assert out.results[2].score == pytest.approx(0.015)  # its fused score times the factor


async def test_a_failed_read_serves_include_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _search(monkeypatch, None, lifecycle="exclude_archived")
    assert _uris(out) == ["old/a", "new/b", "new/c", "new/d"]
    assert [(a.served, a.reason) for a in out.applied] == [("include", "lifecycle_unread")]
    assert out.coverage is not None and out.coverage.trimmed == {}
    guidance = out.results[0].use_guidance
    assert guidance is not None and guidance.lifecycle.status == "unknown"
