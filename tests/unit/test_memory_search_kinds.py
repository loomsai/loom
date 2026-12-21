"""The kind facet of memory.search: `kinds_first` serves the rows of the requested kinds
ahead of the rest and picks none, so the window, the floors and the verdict are those of the
search without it; and `short_summaries` serves a `kind:summary` row by its head with the rest
one memory.get away, while every other row keeps `bodies`."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import shutil
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.read_envelope import Coverage, HeldBack
from server.memory.api.models_loom_search import SearchInput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app.loom_search.tracker_leg import TrackerSearchPlan
from server.memory.app.search.payload import _apply_bodies
from server.memory.domain.context_block import keeps_served_place
from server.memory.domain.memory_kinds import kind_tags, serve_kinds_first
from server.memory.domain.search_types import SHARED_AGENT, SearchHit
from tests.unit._search_plan import NO_DEADLINE, search_plan, turns_found
from tests.unit.memory_search_fakes import install_search_fakes

LESSONS = kind_tags(["false_positive", "maintainer_preference"])
LONG_SUMMARY = "PR#136432 (SQL): lightweight updates refuse TTL columns. " + "changes " * 120


def _hit(
    key: str, score: float, *tags: str, source: str = "fact", text: str = "", ns: str = "n"
) -> _MemorySearchHit:
    h = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=text or f"text of {key}",
        distance=1.0 - score,
        similarity=score,
        rank_score=score,
        source=source,
        namespace=ns,
    )
    h._row_tags = tags
    return h


def _keys(hits: list[Any]) -> list[str]:
    return [h["memory_key"] if isinstance(h, dict) else h.memory_key for h in hits]


def _lead(hits: list[_MemorySearchHit], tags: frozenset[str] = LESSONS) -> list[Any]:
    return serve_kinds_first(hits, tags, keeps_served_place)


# ---------------------------------------------------------------- kind tags


def test_kind_names_become_kind_tags_with_or_without_the_prefix():
    assert kind_tags(["false_positive", "kind:summary", " ", "kind:", " x "]) == {
        "kind:false_positive",
        "kind:summary",
        "kind:x",
    }
    assert kind_tags([]) == frozenset()


# ---------------------------------------------------------------- served order


def test_the_served_rows_lead_with_the_requested_kinds_in_rank_order():
    rows = [
        _hit("s0", 0.9, "kind:summary"),
        _hit("s1", 0.8, "kind:summary"),
        _hit("fp", 0.6, "kind:false_positive"),
        _hit("mp", 0.5, "kind:maintainer_preference"),
    ]
    assert _keys(_lead(rows)) == ["fp", "mp", "s0", "s1"]
    assert _keys(_lead(rows, frozenset())) == _keys(rows)


def test_rows_placed_by_something_other_than_rank_keep_their_places():
    derived = _hit("derived", 1.0, source="derived")
    governed = _hit("governed", 0.0, "kind:false_positive")
    governed.governed = True
    tier = _hit("recent", 0.0, "kind:false_positive")
    tier.score_components = {"recent_first": 1.0}
    pinned = _hit("pin", 0.95, "kind:false_positive")
    pinned.score_components = {"identifier_match": 1.0}
    flagged = _hit("flagged", 0.2, "kind:false_positive")
    flagged.below_threshold = True
    sub_floor = _hit("weak", 0.1, "kind:false_positive")
    sub_floor.score_components = {"below_floor": 1.0}
    stale = _hit("stale", 0.5, "kind:false_positive")
    stale.score_components = {"code_changed_places": -2.0}
    stale._code_settled = True
    rows = [derived, governed, tier, pinned, _hit("s0", 0.9, "kind:summary"), stale]
    rows += [_hit("fp", 0.6, "kind:false_positive"), flagged, sub_floor]
    assert _keys(_lead(rows)) == [
        "derived",
        "governed",
        "recent",
        "pin",
        "fp",
        "stale",
        "s0",
        "flagged",
        "weak",
    ]


def test_a_hit_with_no_tags_read_has_no_kind():
    unread = _hit("u", 0.95)
    unread._row_tags = None
    rows = [unread, _hit("fp", 0.4, "kind:false_positive")]
    assert _keys(serve_kinds_first(rows, LESSONS, lambda h: False)) == ["fp", "u"]


# ---------------------------------------------------------------- short summaries


@pytest.fixture
def excerpt_chars(monkeypatch: pytest.MonkeyPatch) -> int:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_excerpt_chars", 60)
    return 60


def _bodies_pool() -> list[_MemorySearchHit]:
    summary = _hit("pr/136432", 0.9, "kind:summary", text=LONG_SUMMARY)
    lesson = _hit("lesson", 0.6, "kind:false_positive", text="BUG hypothesis rejected: " * 20)
    short = _hit("short-summary", 0.5, "kind:summary", text="PR#1: a typo fix.")
    return [summary, lesson, short]


def _input(bodies: str, short: bool) -> SimpleNamespace:
    return SimpleNamespace(
        bodies=bodies, short_summaries=short, top_k=5, explain=None, namespace="n"
    )


def test_under_full_a_summary_is_served_by_its_head_and_a_lesson_whole(excerpt_chars: int):
    summary, lesson, short = hits = _bodies_pool()
    lesson_text, short_text = lesson.content_excerpt, short.content_excerpt
    assert _apply_bodies(hits, _input("full", True)) == 1
    assert len(summary.content_excerpt) == excerpt_chars
    assert summary.content_excerpt.startswith("PR#136432 (SQL): ")
    assert summary.content_excerpt.endswith("…")
    assert summary.body_truncated is True
    assert summary.next == 'memory.get(namespace="n", memory_key="pr/136432")'
    # a lesson keeps its body; a summary already short is served as it is, unmarked
    assert lesson.content_excerpt == lesson_text and lesson.body_truncated is False
    assert short.content_excerpt == short_text and short.body_truncated is False
    assert short.next == ""


def test_a_summary_from_another_namespace_names_it_in_next(excerpt_chars: int):
    foreign = _hit("pr/1", 0.9, "kind:summary", text=LONG_SUMMARY, ns="other")
    assert _apply_bodies([foreign], _input("full", True)) == 1
    assert foreign.next == 'memory.get(namespace="other", memory_key="pr/1")'


@pytest.mark.parametrize(
    "reader",
    [
        {},
        {"agent": "writer"},
        {"agent": "*", "user_id": "u2"},
        {"agent": "writer", "user_id": "u2", "session_id": "s1"},
    ],
    ids=["every-row", "agent", "user", "session"],
)
def test_a_summary_names_the_identity_of_its_row_in_next(
    excerpt_chars: int, reader: dict[str, str]
):
    """One key holds a row per writer and session, and memory.get reads as the caller's
    agent with user and session '-' unless told otherwise: the call names the row's agent,
    and its user and session where they are not '-', however the search was narrowed. A
    shared row is served short with no call: none reads its copy by key."""
    other, dashed, shared = (_hit(k, 0.9, "kind:summary", text=LONG_SUMMARY) for k in "acd")
    other._row_identity = ("writer", "u2", "s1")
    dashed._row_identity = ("writer", "-", "-")
    shared._row_identity = (SHARED_AGENT, "-", "-")
    search = SimpleNamespace(**{**vars(_input("full", True)), **reader})
    assert _apply_bodies([other, dashed, shared], search) == 3
    assert other.next == (
        'memory.get(namespace="n", memory_key="a", agent="writer", user_id="u2", session_id="s1")'
    )
    assert dashed.next == 'memory.get(namespace="n", memory_key="c", agent="writer")'
    assert shared.body_truncated is True and shared.next == ""


def test_a_quote_in_an_id_stays_in_the_get_named_in_next(excerpt_chars: int):
    row = _hit("a", 0.9, "kind:summary", text=LONG_SUMMARY)
    row._row_identity = ("writer", 'u"2\\', "-")
    assert _apply_bodies([row], _input("full", True)) == 1
    assert (
        row.next == r'memory.get(namespace="n", memory_key="a", agent="writer", user_id="u\"2\\")'
    )


def test_a_summary_the_retry_pass_served_short_is_counted(excerpt_chars: int):
    """The iterative retry's pass clips its rows before they are merged: the merged
    summary is counted where it is served short."""
    summary = _hit("pr/1", 0.9, "kind:summary", text=LONG_SUMMARY)
    assert _apply_bodies([summary], _input("full", True)) == 1
    clipped = summary.content_excerpt
    assert _apply_bodies([summary], _input("full", True)) == 1
    assert summary.content_excerpt == clipped


def test_under_excerpt_every_row_is_clipped_and_only_a_summary_is_marked(excerpt_chars: int):
    summary, lesson, _ = hits = _bodies_pool()
    assert _apply_bodies(hits, _input("excerpt", True)) == 1
    assert len(summary.content_excerpt) == len(lesson.content_excerpt) == excerpt_chars
    assert summary.body_truncated is True and lesson.body_truncated is False


def test_off_full_serves_every_body_as_it_was(excerpt_chars: int):
    hits = _bodies_pool()
    before = [h.content_excerpt for h in hits]
    assert _apply_bodies(hits, _input("full", False)) == 0
    assert [h.content_excerpt for h in hits] == before
    assert not any(h.body_truncated for h in hits)


@pytest.mark.parametrize("bodies", ["unit", "source"])
def test_whole_values_asked_for_stay_whole(excerpt_chars: int, bodies: str):
    hits = _bodies_pool()
    before = [h.content_excerpt for h in hits]
    assert _apply_bodies(hits, _input(bodies, True)) == 0
    assert [h.content_excerpt for h in hits] == before


def test_none_blanks_a_summary_without_marking_it(excerpt_chars: int):
    summary, _, _ = hits = _bodies_pool()
    assert _apply_bodies(hits, _input("none", True)) == 0
    assert summary.content_excerpt == "" and summary.body_truncated is False


def test_a_summary_that_is_a_constraint_is_read_whole(excerpt_chars: int):
    summary = _hit("c", 0.9, "kind:summary", "constraint", text="never " * 100)
    text = summary.content_excerpt
    assert _apply_bodies([summary], _input("full", True)) == 0
    assert summary.content_excerpt == text


def test_a_summary_that_is_a_decision_is_read_whole(excerpt_chars: int):
    summary = _hit("d", 0.9, "kind:summary", text="we chose " * 100)
    summary.memory_type = "decision"
    text = summary.content_excerpt
    assert _apply_bodies([summary], _input("full", True)) == 0
    assert summary.content_excerpt == text and summary.body_truncated is False


# ---------------------------------------------------------------- the wire


def test_the_wire_fields_default_to_rank_order_and_stored_bodies():
    s = MemorySearchInput(org="o", namespace="n", query="q")
    assert s.kinds_first == [] and s.short_summaries is False
    assert SearchInput(org="o", namespace="n", query="q").kinds_first == []
    with pytest.raises(ValueError):
        MemorySearchInput(org="o", namespace="n", query="q", kinds_first=["k"] * 17)


# ---------------------------------------------------------------- memory.search


def _svc(key: str, sim: float, *tags: str, text: str = "") -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=text or f"note {key} about lightweight updates",
        distance=1.0 - sim,
        rank_score=sim,
        tags=list(tags),
    )


@pytest.fixture
def search_state(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.30, raising=False)
    return install_search_fakes(monkeypatch)


def _search(**overrides: Any) -> MemorySearchOutput:
    from server.memory.app.search import handle_memory_search

    fields: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "query": "lightweight update of TTL columns",
        "namespace_scope": "this",
        "auto_touch": False,
        **overrides,
    }
    return asyncio.run(handle_memory_search(MemorySearchInput(**fields)))


def _verdict(out: MemorySearchOutput) -> tuple[Any, ...]:
    return (out.abstain, out.abstain_code, out.retrieval_confidence, out.retrieval_risk)


def test_the_search_serves_the_kinds_first_and_keeps_its_window_and_verdict(search_state):
    search_state.hits_by_ns["ns"] = [
        _svc("s0", 0.62, "kind:summary"),
        _svc("s1", 0.60, "kind:summary"),
        _svc("fp", 0.55, "kind:false_positive"),
        _svc("s2", 0.50, "kind:summary"),
    ]
    ranked = _search(top_k=3)
    lead = _search(top_k=3, kinds_first=["false_positive"])
    assert _keys(ranked.results) == ["s0", "s1", "fp"]
    assert _keys(lead.results) == ["fp", "s0", "s1"]
    assert _verdict(lead) == _verdict(ranked)
    assert lead.retrieval_work["kinds_first_served"] == 1
    assert "kinds_first_served" not in ranked.retrieval_work


@pytest.mark.parametrize(("floor_mode", "top_k"), [("drop", 5), ("readmit", 8)])
def test_a_lesson_under_the_floor_is_neither_lifted_nor_led(
    search_state, floor_mode: str, top_k: int
):
    search_state.hits_by_ns["ns"] = [
        _svc(f"s{i}", 0.60 - i * 0.02, "kind:summary") for i in range(6)
    ] + [_svc(f"l{i}", 0.15 - i * 0.01, "kind:false_positive") for i in range(3)]
    common = {"top_k": top_k, "min_similarity": 0.22, "floor_mode": floor_mode}
    ranked = _search(**common)
    lead = _search(**common, kinds_first=["false_positive"])
    assert _keys(lead.results) == _keys(ranked.results)
    assert _verdict(lead) == _verdict(ranked)
    if floor_mode == "drop":
        assert _keys(lead.results) == ["s0", "s1", "s2", "s3", "s4"]
    else:  # the sub-floor lessons fill the ask, after the confident rows
        assert _keys(lead.results)[-2:] == ["l0", "l1"]


def test_a_lesson_moved_for_stale_code_is_not_lifted(search_state, monkeypatch):
    from server.memory.app import code_link_reads

    async def annotate(input: Any, pool: list[Any]) -> None:
        for h in pool:
            h._code_ranked_down = h.memory_key == "stale"

    monkeypatch.setattr(code_link_reads, "annotate_hits", annotate)
    search_state.hits_by_ns["ns"] = [_svc("stale", 0.62, "kind:false_positive")] + [
        _svc(f"s{i}", 0.60 - i * 0.02, "kind:summary") for i in range(3)
    ]
    search_state.hits_by_ns["ns"].append(_svc("fp", 0.50, "kind:false_positive"))
    ranked = _search(top_k=5)
    lead = _search(top_k=5, kinds_first=["false_positive"])
    assert _keys(ranked.results) == ["s0", "s1", "s2", "stale", "fp"]
    assert _keys(lead.results) == ["fp", "s0", "s1", "stale", "s2"]


def test_a_question_about_order_in_time_leads_with_the_kinds(search_state, monkeypatch):
    """The window of a question about which came first is in rank order too, so the kinds
    lead it; a lesson whose code changed, which such a search leaves unmoved, stays where
    it is."""
    from server.memory.app import code_link_reads
    from server.memory.app.search import handler

    enrich = handler._resolve_query_enrichment

    async def dated(input: Any, work: Any) -> Any:
        obs, parsed, (dates, _intent, *rest) = await enrich(input, work)
        return obs, parsed, (dates, "asc", *rest)

    async def annotate(input: Any, pool: list[Any]) -> None:
        for h in pool:
            h._code_ranked_down = h.memory_key == "stale"

    monkeypatch.setattr(handler, "_resolve_query_enrichment", dated)
    monkeypatch.setattr(code_link_reads, "annotate_hits", annotate)
    search_state.hits_by_ns["ns"] = [
        _svc("s0", 0.62, "kind:summary"),
        _svc("stale", 0.60, "kind:false_positive"),
        _svc("s1", 0.58, "kind:summary"),
        _svc("fp", 0.50, "kind:false_positive"),
    ]
    ranked = _search(top_k=4)
    out = _search(top_k=4, kinds_first=["false_positive"])
    assert _keys(ranked.results) == ["s0", "stale", "s1", "fp"]
    assert _keys(out.results) == ["fp", "stale", "s0", "s1"]
    assert out.retrieval_work["kinds_first_served"] == 2


def test_on_a_question_about_time_the_reader_block_keeps_its_date_order(search_state):
    """`kinds_first` orders `results`; the reader block reads its rows as memory.ask does,
    in date order for a question about time."""

    search_state.hits_by_ns["ns"] = [
        replace(_svc("s0", 0.62, "kind:summary"), valid_at="2026-01-05"),
        replace(_svc("fp", 0.50, "kind:false_positive"), valid_at="2026-03-01"),
        replace(_svc("s1", 0.58, "kind:summary"), valid_at="2026-02-10"),
    ]
    out = _search(
        query="when did lightweight updates of TTL columns change",
        top_k=3,
        render="reader",
        kinds_first=["false_positive"],
    )
    assert _keys(out.results) == ["fp", "s0", "s1"]
    block = out.reader_block
    assert block.index("[s0]") < block.index("[s1]") < block.index("[fp]")


def test_without_a_time_cue_the_reader_block_reads_the_rank_order(search_state):
    """`kinds_first` orders `results` only: for a question with no time cue the reader block
    reads the rows in rank order, as memory.ask does, the block served without it."""
    search_state.hits_by_ns["ns"] = [
        _svc("s0", 0.62, "kind:summary"),
        _svc("fp", 0.50, "kind:false_positive"),
    ]
    ranked = _search(top_k=2, render="reader")
    led = _search(top_k=2, render="reader", kinds_first=["false_positive"])
    assert _keys(ranked.results) == ["s0", "fp"] and _keys(led.results) == ["fp", "s0"]
    assert led.reader_block == ranked.reader_block
    assert led.reader_block.index("[s0]") < led.reader_block.index("[fp]")


def test_loom_search_reads_its_reader_block_in_the_order_answer_first_leaves(
    search_state, monkeypatch
):
    """In `loom_search`'s memory section `kinds_first` orders `results` only; the reader
    block is the one served without it."""
    search_state.hits_by_ns["ns"] = [
        _svc("s0", 0.62, "kind:summary"),
        _svc("s1", 0.58, "kind:summary"),
        _svc("fp", 0.50, "kind:false_positive"),
    ]
    _stub_loom_search_legs(monkeypatch, [])
    ranked = _sections([], namespace_scope="this")["memory"]
    led = _sections(["false_positive"], namespace_scope="this")["memory"]
    assert _keys(ranked["results"]) == ["s0", "s1", "fp"]
    # s0 is the home fact that leads, so it keeps the first place
    assert _keys(led["results"]) == ["s0", "fp", "s1"]
    assert led["reader_block"] == ranked["reader_block"]


def test_the_mark_a_row_served_short_ends_with_is_the_one_the_plugins_keep() -> None:
    """The plugins' per-prompt recall keeps the server's call when it cuts a line that ends
    with `cut_mark`, over the several lines `one_item` makes of a head; a mark reworded on
    one side would leave the plugins naming only the key. The mark of no call is not the
    server's to them: `context.pack` writes a mark only with a call."""

    from server.memory.domain.context_layout import one_item
    from server.memory.domain.cut_mark import cut_mark

    root = pathlib.Path(__file__).resolve().parents[2]
    call = 'memory.get(namespace="ns", memory_key="pr/7", agent="pr-bot", session_id="s1")'
    line = one_item("- [memory:ns/pr/7] PR#7 head…\nits second line…")
    for plugin in ("claude-code-plugin", "codex-plugin"):
        lib = root / "integrations" / plugin / "lib" / "prompt-recall.mjs"
        server_rest = re.search(r"^const SERVER_REST = /(.+)/(\w*);$", lib.read_text(), re.M)
        assert server_rest and set(server_rest.group(2)) <= {"s"}, plugin
        pattern = re.compile(server_rest.group(1), re.S if server_rest.group(2) else 0)
        rest = pattern.search(f"{line}{cut_mark(call)}")
        assert rest and (rest.group(1), rest.group(2)) == (line, call), plugin
        assert not pattern.search(f"{line}{cut_mark('')}"), plugin


def test_the_unit_body_budget_follows_the_served_order(search_state, monkeypatch):
    import server.memory.store as repo

    async def bodies(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        return [SimpleNamespace(memory_key=k, value="w" * 600, sensitivity="") for k in keys]

    monkeypatch.setattr(repo, "get_many_by_keys", bodies)
    search_state.hits_by_ns["ns"] = [
        _svc("s0", 0.62, "kind:summary"),
        _svc("fp", 0.55, "kind:false_positive"),
    ]
    # each body costs 150 tokens of the 200: the first row served gets it
    common: dict[str, Any] = {"top_k": 2, "bodies": "unit", "body_budget_tokens": 200}
    ranked, lead = _search(**common), _search(**common, kinds_first=["false_positive"])
    assert [(h.memory_key, h.body_truncated) for h in ranked.results] == [
        ("s0", False),
        ("fp", True),
    ]
    assert [(h.memory_key, h.body_truncated) for h in lead.results] == [
        ("fp", False),
        ("s0", True),
    ]


def test_the_search_serves_a_summary_by_its_head(search_state):
    search_state.hits_by_ns["ns"] = [
        _svc("pr/136432", 0.60, "kind:summary", text=LONG_SUMMARY),
        _svc("fp", 0.55, "kind:false_positive"),
    ]
    out = _search(top_k=2, bodies="full", short_summaries=True)
    summary, lesson = out.results
    assert summary.body_truncated is True and len(summary.content_excerpt) <= 200
    assert summary.next == 'memory.get(namespace="ns", memory_key="pr/136432")'
    assert lesson.body_truncated is False
    assert out.retrieval_work["summaries_short"] == 1


def test_the_reader_block_ends_each_summary_served_short_with_its_call(search_state):
    """Two rows of one summary key, under two sessions: under `render="reader"` each
    paragraph of the block ends with the call that reads its own row."""

    search_state.hits_by_ns["ns"] = [
        replace(
            _svc("pr/7", sim, "kind:summary", text=f"PR#7 as told in {s}: " + "changes " * 120),
            identity=("pr-bot", "-", s),
            session_id=s,
        )
        for s, sim in (("s1", 0.60), ("s2", 0.58))
    ]
    out = _search(render="reader", bodies="full", short_summaries=True)
    assert {r.session_id: r.next for r in out.results} == {
        s: f'memory.get(namespace="ns", memory_key="pr/7", agent="pr-bot", session_id="{s}")'
        for s in ("s1", "s2")
    }
    for r in out.results:
        assert r.body_truncated is True
        assert f"{r.content_excerpt} [cut here: {r.next} reads the whole record]" in (
            out.reader_block
        )


# ---------------------------------------------------------------- loom_search and context.pack


def _stub_loom_search_legs(monkeypatch: pytest.MonkeyPatch, conversations: list[Any]) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
    from server.memory.app.loom_search import fanout
    from tests.unit.checked_repo_search_fakes import install_repo_search

    async def nothing(*a: Any, **k: Any) -> Any:
        return []

    async def all_hits(hits: Any, *a: Any) -> Any:
        return hits

    async def conversation_leg(*a: Any) -> Any:
        return turns_found(conversations)

    async def namespaces(org: str, ns: str, scope: Any) -> tuple[list[str], list[str]]:
        return [ns, "other"], []

    async def knowledge(inp: Any, *, repo_namespace: str) -> Any:
        return KnowledgeSearchOutput(results=[], embedding_model="fake")

    monkeypatch.setattr(fanout, "search_profile", nothing)
    monkeypatch.setattr(fanout, "_conversation_leg", conversation_leg)
    monkeypatch.setattr(fanout, "tracker_leg", nothing)
    monkeypatch.setattr(fanout, "served_hits", all_hits)
    monkeypatch.setattr(fanout, "request_scope", lambda: None)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", namespaces)
    monkeypatch.setattr("server.memory.app.loom_search.answer_first.precision_floor", lambda: 0.0)
    install_repo_search(monkeypatch, knowledge)


def _searched(kinds_first: list[str], **overrides: Any) -> tuple[dict[str, Any], Coverage]:
    from server.memory.app.loom_search import fanout

    fields: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "query": "lightweight update of TTL columns",
        "top_k": 5,
        "kinds_first": kinds_first,
        "namespace_scope": "all_mine",
        **overrides,
    }

    async def run() -> tuple[dict[str, Any], Coverage]:
        return await fanout.search_sections(await search_plan(**fields), NO_DEADLINE)

    return asyncio.run(run())


def _sections(kinds_first: list[str], **overrides: Any) -> dict[str, Any]:
    return _searched(kinds_first, **overrides)[0]


def _held_back(cov: Coverage) -> dict[str, HeldBack]:
    """The hits each leg held back behind a leading answer."""
    return {leg.leg: leg.held_back for leg in cov.legs if leg.held_back}


def test_loom_search_judges_its_lead_in_rank_order_then_serves_the_kinds_first(monkeypatch):
    """A home lesson led by kind is not the home fact `answer_first` withholds the other
    sections for: the lead is the best match, from another namespace here."""
    from datetime import UTC, datetime

    from server.knowledge.api.models_conversations import _ConversationHit
    from server.memory.app.loom_search import fanout

    foreign = _hit("other/fact", 0.45, ns="other")
    lesson = _hit("review/false_positive/ttl", 0.40, "kind:false_positive", ns="ns")
    seen: list[MemorySearchInput] = []

    async def memory_leg(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        seen.append(inp)
        return MemorySearchOutput(results=[foreign, lesson], embedding_model="fake")

    turn = _ConversationHit(
        ref="session:t#1",
        thread_id="t",
        msg_id="m",
        said="user",
        content_excerpt="ttl",
        ts=datetime.now(UTC),
        match="lexical",
    )
    _stub_loom_search_legs(monkeypatch, [turn])
    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory_leg)
    payload, cov = _searched(["false_positive"])
    assert _keys(payload["memory"]["results"]) == ["review/false_positive/ttl", "other/fact"]
    # beside the dumped rows, their search models in served order, for the read receipt
    assert [id(m) for m in payload[fanout.SERVED_MEMORY_HITS]] == [id(lesson), id(foreign)]
    assert _held_back(cov) == {}
    assert len(payload["conversations"]["results"]) == 1
    # the memory search ran in rank order; loom_search ordered its kept rows
    assert [(i.kinds_first, i.short_summaries) for i in seen] == [([], True)]


def _memory_leg(monkeypatch: pytest.MonkeyPatch, out: MemorySearchOutput) -> None:
    from server.memory.app.loom_search import fanout

    async def memory_leg(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        return out

    _stub_loom_search_legs(monkeypatch, [])
    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory_leg)


def test_search_query_serves_the_kinds_first(monkeypatch):
    from server.memory.app.loom_search import handler

    async def nothing(*a: Any, **k: Any) -> Any:
        return None

    rows = [_hit("other/fact", 0.45, ns="other"), _hit("fp", 0.40, "kind:false_positive")]
    _memory_leg(monkeypatch, MemorySearchOutput(results=rows, embedding_model="fake"))
    monkeypatch.setattr("server.observability.capture_consent.narrow_to", nothing)
    monkeypatch.setattr("server.memory.app.loom_search.plan.repo_namespace_in_scope", nothing)
    monkeypatch.setattr("server.memory.app.loom_search.plan.prepare_tracker_search", nothing)
    query = SearchInput(
        org="o", namespace="ns", agent="a", query="q", kinds_first=["false_positive"]
    )
    out = asyncio.run(handler.handle_search(query))
    assert _keys(out.memory["results"]) == ["fp", "other/fact"]
    # the answer keeps the served rows' models for its receipt and serves none of them
    assert [id(m) for m in out._memory_hits] == [id(rows[1]), id(rows[0])]
    assert set(out.model_dump()) >= {"memory"} and "_memory_hits" not in out.model_dump()


def test_loom_search_leaves_a_lesson_moved_for_stale_code_where_it_is(monkeypatch):
    stale = _hit("stale", 0.45, "kind:false_positive", ns="other")
    stale.score_components = {"code_changed_places": -1.0}
    stale._code_settled = True
    rows = [_hit("other/fact", 0.50, ns="other"), stale, _hit("fp", 0.40, "kind:false_positive")]
    _memory_leg(monkeypatch, MemorySearchOutput(results=rows, embedding_model="fake"))
    payload = _sections(["false_positive"])
    assert _keys(payload["memory"]["results"]) == ["fp", "stale", "other/fact"]


def test_loom_search_keeps_the_home_fact_that_leads_first(monkeypatch):
    lead = _hit("home/fact", 0.50, ns="ns")
    lesson = _hit("fp", 0.49, "kind:false_positive", ns="ns")
    out = MemorySearchOutput(
        results=[lead, lesson, _hit("far", 0.1, ns="other")], embedding_model="f"
    )
    _memory_leg(monkeypatch, out)
    payload, cov = _searched(["false_positive"])
    assert _held_back(cov) == {"memory": HeldBack(count=1, reason="home_fact_leads")}
    assert _keys(payload["memory"]["results"]) == ["home/fact", "fp"]


@pytest.mark.parametrize("explain", [False, True])
@pytest.mark.parametrize(
    ("rows", "served"),
    [
        # the home fact leads from the top; a home lesson is not lifted over it
        (
            [("home/fact", 0.50, "ns", ()), ("fp", 0.49, "ns", ("kind:false_positive",))],
            ["home/fact", "fp"],
        ),
        # it leads from below a foreign fact within the margin, and goes first
        (
            [("other/fact", 0.45, "other", ()), ("home/fact", 0.44, "ns", ())],
            ["home/fact", "other/fact"],
        ),
    ],
)
def test_loom_search_keeps_the_home_fact_that_leads_first_with_nothing_withheld(
    monkeypatch, explain: bool, rows: list[Any], served: list[str]
):
    hits = [_hit(key, sim, *tags, ns=ns) for key, sim, ns, tags in rows]
    _memory_leg(monkeypatch, MemorySearchOutput(results=hits, embedding_model="fake"))
    payload, cov = _searched(["false_positive"], explain=explain)
    assert _held_back(cov) == {}
    assert _keys(payload["memory"]["results"]) == served


@pytest.mark.parametrize("explain", [False, True])
def test_explain_serves_the_kinds_first_order_with_the_rows_it_keeps_in_place(
    monkeypatch, explain: bool
):
    """The foreign fact the home fact makes redundant is withheld, or under `explain` kept
    in its place: the lesson is lifted over the same rows either way."""
    stale = _hit("home/stale", 0.53, ns="ns")
    stale.score_components = {"code_changed_places": -1.0}
    stale._code_settled = True
    rows = [
        _hit("home/fact", 0.55, ns="ns"),
        _hit("other/fact", 0.50, ns="other"),
        stale,
        _hit("home/a", 0.52, ns="ns"),
        _hit("home/fp", 0.45, "kind:false_positive", ns="ns"),
    ]
    _memory_leg(monkeypatch, MemorySearchOutput(results=rows, embedding_model="fake"))
    keys = _keys(_sections(["false_positive"], explain=explain)["memory"]["results"])
    assert [k for k in keys if k != "other/fact"] == [
        "home/fact",
        "home/stale",
        "home/fp",
        "home/a",
    ]
    assert ("other/fact" in keys) == explain


def test_explain_with_a_tracker_verdict_lifts_no_lesson_past_the_verdict_cap(monkeypatch):
    """A leading verdict serves VERDICT_MEMORY_MAX memory rows and lifts the lesson among
    them; under `explain` the rows past the cap are kept in their places, a lesson too."""
    from server.memory.app.loom_search import fanout
    from server.tracker.domain.defect_answer import VERDICT_MEMORY_MAX

    async def verdict(*a: Any, **k: Any) -> Any:
        return {"verdict": "none", "results": []}

    rows = [
        _hit("home/0", 0.60, ns="ns"),
        _hit("home/1", 0.59, ns="ns"),
        _hit("home/fp1", 0.58, "kind:false_positive", ns="ns"),
        _hit("home/3", 0.57, ns="ns"),
        _hit("home/fp2", 0.56, "kind:false_positive", ns="ns"),
    ]
    _memory_leg(monkeypatch, MemorySearchOutput(results=rows, embedding_model="fake"))
    monkeypatch.setattr(fanout, "tracker_leg", verdict)
    tracker = TrackerSearchPlan("o", ("tracker-a",), deadline=0.0, namespace_limit=1)
    served, cov = _searched(["false_positive"], tracker_plan=tracker)
    assert VERDICT_MEMORY_MAX == 3
    assert _held_back(cov) == {"memory": HeldBack(count=2, reason="tracker_verdict_leads")}
    assert _keys(served["memory"]["results"]) == ["home/fp1", "home/0", "home/1"]
    explained, cov = _searched(["false_positive"], explain=True, tracker_plan=tracker)
    assert _held_back(cov) == {}
    assert _keys(explained["memory"]["results"]) == [
        "home/fp1",
        "home/0",
        "home/1",
        "home/3",
        "home/fp2",
    ]


def _heads_at(monkeypatch: pytest.MonkeyPatch, version: int) -> None:
    """Every fact a later page asks about still has the revision `version` as its head: a
    parked fact is served only on that evidence."""
    from server.memory.app.search import guidance

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        return {key: {"version": version, "status": "active"} for key in keys}

    monkeypatch.setattr(guidance, "guidance_heads", heads)


def test_loom_search_serves_a_later_page_in_its_parked_order(search_state, monkeypatch):
    from server.memory.app import search_pages as sp

    # a chunk, so no home fact leads and holds its place
    older = _hit("older", 0.50, source="chunk", ns="ns")
    fact = _hit("fp", 0.45, "kind:false_positive", ns="ns")
    fact.version, fact._row_identity = 3, ("a", "-", "-")
    _heads_at(monkeypatch, 3)
    tail = [older, fact]
    content = sp.encode_page(
        query="q",
        top_k=2,
        candidates_total=2,
        tail=tail,
        namespaces_searched=["ns"],
        namespaces_skipped=[],
    )

    async def load_page(*a: Any, **k: Any) -> dict[str, Any]:
        return json.loads(content)

    monkeypatch.setattr(sp, "load_page", load_page)
    _stub_loom_search_legs(monkeypatch, [])
    page = sp.make_handle(sp.page_blob_key(content), 0)
    payload = _sections(["false_positive"], page=page, namespace_scope="this", top_k=2)
    assert _keys(payload["memory"]["results"]) == ["older", "fp"]


def test_a_summary_parked_for_a_later_page_names_its_row_there(search_state, monkeypatch):
    """The first page parks its tail (`encode_page`, `store_page`) and the later page reads
    it back (`load_page`, `unparked`): the summary it serves by its head names in `next`
    the memory.get of the row the vector leg read, its agent and session included."""
    import server.core.ch as ch_mod
    from tests.unit._memory_search_pkg import patch_handler_name

    parked: dict[str, str] = {}

    class _PageCH:
        async def query_all(self, sql: str, params: dict | None = None) -> list[dict]:
            return []

        async def query_one(self, sql: str, params: dict | None = None) -> dict | None:
            key = str((params or {}).get("key") or "")
            return {"content": parked[key]} if "context_blobs" in sql and key in parked else None

        async def insert(self, table: str, rows: list[dict], settings: Any = None) -> None:
            parked.update({r["blob_key"]: r["content"] for r in rows if "context_blobs" in table})

    ch = _PageCH()
    patch_handler_name(monkeypatch, "get_client", lambda: ch)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    summary = _svc("pr/7", 0.50, "kind:summary", text=LONG_SUMMARY)
    search_state.hits_by_ns["ns"] = [
        _svc("fp", 0.60, "kind:false_positive"),
        replace(summary, identity=("pr-bot", "-", "s2"), version=3),
    ]
    _heads_at(monkeypatch, 3)
    shape = {"top_k": 1, "bodies": "full", "short_summaries": True}
    first = _search(**shape, paging=True)
    assert _keys(first.results) == ["fp"] and first.next_page and len(parked) == 1
    (row,) = _search(**shape, page=first.next_page).results
    assert row.memory_key == "pr/7" and row.body_truncated and len(row.content_excerpt) <= 200
    assert (
        row.next == 'memory.get(namespace="ns", memory_key="pr/7", agent="pr-bot", session_id="s2")'
    )


def test_search_trace_takes_kinds_first_and_short_summaries_and_answers_the_same(monkeypatch):
    """memory.search_trace takes memory.search's input, the two fields with it, and scores
    the vector leg alone: neither field leads a row or clips a summary there."""
    import server.memory.app.retrieval as retrieval
    from server.memory.api.models_search import MemorySearchTraceInput
    from server.memory.app.search import trace
    from server.memory.domain.search_types import SearchTraceHit

    class _Embedder:
        model_name = "m"

    async def embed_query(_embed: Any, _text: str, _inp: Any, _model: str) -> Any:
        return [1.0], {}

    async def scored(_q: Any) -> list[SearchTraceHit]:
        summary = _svc("pr/7", 0.60, "kind:summary", text=LONG_SUMMARY)
        lesson = _svc("fp", 0.55, "kind:false_positive")
        return [SearchTraceHit(**vars(h)) for h in (summary, lesson)]

    monkeypatch.setattr(trace, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(trace, "embed_query", embed_query)
    monkeypatch.setattr(retrieval, "vector_search_trace", scored)
    base = {"org": "o", "namespace": "ns", "agent": "*", "query": "q"}
    plain = asyncio.run(trace.handle_memory_search_trace(MemorySearchTraceInput(**base)))
    fields = {"kinds_first": ["false_positive"], "short_summaries": True}
    shaped = asyncio.run(trace.handle_memory_search_trace(MemorySearchTraceInput(**base, **fields)))
    assert shaped.model_dump() == plain.model_dump()
    assert _keys(plain.results) == ["pr/7", "fp"]
    assert plain.results[0].content_excerpt == LONG_SUMMARY


def test_loom_search_serves_a_summary_by_its_head(search_state, monkeypatch):
    search_state.hits_by_ns["ns"] = [
        _svc("pr/136432", 0.60, "kind:summary", text=LONG_SUMMARY),
        _svc("fp", 0.55, "kind:false_positive"),
    ]
    _stub_loom_search_legs(monkeypatch, [])
    payload = _sections(["false_positive"], namespace_scope="this", bodies="full")
    # the summary is the home fact the section leads with, so it stays first
    summary, lesson = payload["memory"]["results"]
    assert summary["memory_key"] == "pr/136432" and lesson["memory_key"] == "fp"
    assert summary["body_truncated"] is True and len(summary["content_excerpt"]) <= 200
    # the reader block is rendered from the short body too, and names the call that
    # reads the rest
    block = payload["memory"]["reader_block"]
    assert "PR#136432" in block and "changes " * 30 not in block
    assert f"… [cut here: {summary['next']} reads the whole record]" in block


@pytest.mark.parametrize("reader", ["memory.search", "loom_search"])
def test_a_long_row_left_out_for_the_body_budget_ends_its_paragraph_with_its_call(
    search_state, monkeypatch, reader: str
):
    """An answer-bearing fact's excerpt runs to 4,096 characters
    (LOOM_MEMORY_STRUCTURED_ANSWER_EXCERPT_LIMIT), and the reader block cuts each excerpt
    at READER_EXCERPT_CHARS. A row `bodies="unit"` leaves out for the budget keeps its
    excerpt, so its paragraph is cut to fit the call that reads the rest."""
    import server.memory.store as repo
    from server.memory.app.ask.reader_render import READER_EXCERPT_CHARS

    async def bodies(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        # 5,000 tokens: over memory.search's 200 and loom_search's default 4,000
        return [SimpleNamespace(memory_key=k, value="w" * 20_000, sensitivity="") for k in keys]

    monkeypatch.setattr(repo, "get_many_by_keys", bodies)
    answer = ("1. tag the release build and wait for the image; " * 90)[:4096]
    search_state.hits_by_ns["ns"] = [_svc("release/checklist", 0.60, text=answer)]
    if reader == "memory.search":
        out = _search(top_k=1, bodies="unit", body_budget_tokens=200, render="reader")
        (row,) = (r.model_dump() for r in out.results)
        block = out.reader_block
    else:
        _stub_loom_search_legs(monkeypatch, [])
        payload = _sections([], namespace_scope="this", bodies="unit")
        (row,) = payload["memory"]["results"]
        block = payload["memory"]["reader_block"]
    assert row["body_truncated"] is True and row["content_excerpt"] == answer
    mark = f" [cut here: {row['next']} reads the whole record]"
    (paragraph,) = block.split("\n\n")
    assert paragraph.endswith(mark)
    excerpt = paragraph.split("(semantic) ", 1)[1]
    assert len(excerpt) == READER_EXCERPT_CHARS and answer.startswith(excerpt[: -len(mark)])


def _shared_copies(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """loom.shared answers every key with `value` (stored as JSON text)."""
    from server.memory.store import shared as shared_repo

    async def shared_values(
        org: str, namespace: str, keys: list[str]
    ) -> dict[str, tuple[str, int]]:
        return {k: (json.dumps(value), 1) for k in keys}

    monkeypatch.setattr(shared_repo, "shared_values", shared_values)


@pytest.mark.parametrize("mode", ["unit", "source"])
def test_a_shared_row_is_served_its_copy_in_loom_shared(search_state, monkeypatch, mode: str):
    """A shared row's copy is in loom.shared, and a read of its key in loom.memory answers
    with another row (here one whose value fits the body budget): the row is served its
    copy. `source` runs the same step first, so a row with no linked passage served (none
    here) keeps its copy there too."""
    import server.memory.store as repo

    async def bodies(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        return [SimpleNamespace(memory_key=k, value="w" * 8_000, sensitivity="") for k in keys]

    monkeypatch.setattr(repo, "get_many_by_keys", bodies)
    copy = "The release checklist the team shares. " + "step " * 300 + "Sign off."
    _shared_copies(monkeypatch, copy)
    from server.memory.domain.excerpt import build_excerpt

    clip = build_excerpt(json.dumps(copy), memory_key="release/checklist")  # as promote clips
    shared = replace(_svc("release/checklist", 0.60, text=clip), identity=(SHARED_AGENT, "-", "-"))
    search_state.hits_by_ns["ns"] = [shared]
    out = _search(top_k=1, bodies=mode, render="reader")
    (row,) = (r.model_dump() for r in out.results)
    assert row["content_excerpt"] == copy
    assert row["body_truncated"] is False and row["next"] == ""
    assert (out.bodies_returned, out.bodies_elided, out.tokens_returned) == (1, 0, len(copy) // 4)


@pytest.mark.parametrize("reader", ["memory.search", "loom_search"])
def test_a_shared_row_over_the_body_budget_keeps_its_clip(search_state, monkeypatch, reader: str):
    """A shared row whose copy the body budget leaves out keeps its clip. memory.get reads no
    copy, so its `next` is memory.search with a larger `body_budget_tokens`; search.query
    takes no `body_budget_tokens`, so there it ends with the mark alone."""

    import server.memory.store as repo
    from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT, cut_mark, rest_call

    async def bodies(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        return [SimpleNamespace(memory_key=k, value="w" * 8_000, sensitivity="") for k in keys]

    monkeypatch.setattr(repo, "get_many_by_keys", bodies)
    _shared_copies(monkeypatch, "step " * 4_000)
    text = "The release checklist the team shares. " + "step " * 300
    shared = replace(_svc("release/checklist", 0.60, text=text), identity=(SHARED_AGENT, "-", "-"))
    search_state.hits_by_ns["ns"] = [shared]
    if reader == "memory.search":
        out = _search(top_k=1, bodies="unit", render="reader")
        (row,) = (r.model_dump() for r in out.results)
        block = out.reader_block
        assert (out.bodies_returned, out.bodies_elided, out.tokens_returned) == (0, 1, 0)
        call = LARGER_BUDGET_NEXT
    else:
        _stub_loom_search_legs(monkeypatch, [])
        payload = _sections([], namespace_scope="this", bodies="unit")
        (row,) = payload["memory"]["results"]
        block = payload["memory"]["reader_block"]
        call = ""
    assert row["content_excerpt"] == text
    assert row["body_truncated"] is True and row["next"] == call and rest_call(row) == call
    assert block.endswith(cut_mark(call)) and "memory.get" not in block


def test_under_source_a_row_over_the_body_budget_is_served_short_as_under_unit(
    search_state, monkeypatch
):
    """`bodies="source"` reads the stored values as `unit` does before it serves the linked
    passages, so a row over the budget is served short the same way: its `next` names the
    memory.get that reads its row, and its reader paragraph ends with that call. A shared
    row, whose copy memory.get does not read, names memory.search with a larger budget."""
    import server.memory.store as repo
    from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT

    async def bodies(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        return [SimpleNamespace(memory_key=k, value="w" * 20_000, sensitivity="") for k in keys]

    monkeypatch.setattr(repo, "get_many_by_keys", bodies)
    _shared_copies(monkeypatch, "w" * 20_000)
    own = _svc("release/checklist", 0.61, text="The release checklist. " + "step " * 300)
    shared = _svc("release/shared", 0.60, text="The checklist the team shares. " + "step " * 300)
    search_state.hits_by_ns["ns"] = [
        replace(own, identity=("release-bot", "-", "s1")),
        replace(shared, identity=(SHARED_AGENT, "-", "-")),
    ]
    out = _search(top_k=2, bodies="source", body_budget_tokens=200, render="reader")
    rows = {r.memory_key: r.model_dump() for r in out.results}
    mine, theirs = rows["release/checklist"], rows["release/shared"]
    assert mine["body_truncated"] is True and mine["next"] == (
        'memory.get(namespace="ns", memory_key="release/checklist", agent="release-bot", '
        'session_id="s1")'
    )
    assert theirs["body_truncated"] is True and theirs["next"] == LARGER_BUDGET_NEXT
    paragraphs = out.reader_block.split("\n\n")
    for call in (mine["next"], LARGER_BUDGET_NEXT):
        assert (
            sum(p.endswith(f" [cut here: {call} reads the whole record]") for p in paragraphs) == 1
        )


def test_a_record_keeps_the_text_read_from_its_own_row(search_state, monkeypatch):
    """A record hit is a row of loom.memory_records, keyed by its parent fact. A read of
    that key in loom.memory answers with the parent fact's row (here one whose value fits
    the body budget), not the record. The records leg renders the record from its own row
    with no length clip, so the record keeps that text and is not served short."""
    import server.memory.store as repo

    async def bodies(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        return [SimpleNamespace(memory_key=k, value="w" * 8_000, sensitivity="") for k in keys]

    monkeypatch.setattr(repo, "get_many_by_keys", bodies)
    text = "checklist record " * 100
    record = replace(
        _svc("release/checklist", 0.60, text=text),
        source="record",
        source_resource_id="r1",
        memory_type="record",
    )
    search_state.hits_by_ns["ns"] = [record]
    out = _search(top_k=1, bodies="unit", render="reader")
    (row,) = (r.model_dump() for r in out.results)
    assert row["source"] == "record" and row["content_excerpt"] == text
    assert row["body_truncated"] is False and row["next"] == ""
    assert (out.bodies_returned, out.bodies_elided, out.tokens_returned) == (0, 0, 0)
    assert "[cut here" not in out.reader_block


def test_search_query_names_no_call_for_a_governed_definition_over_the_body_budget(monkeypatch):
    """memory.search names itself for a governed definition over the body budget, with the
    same arguments and a larger `body_budget_tokens`. search.query takes no
    `body_budget_tokens`: its search names no larger budget, so there the definition, a
    shared row, ends with the mark alone."""
    from server.memory.app import search
    from server.memory.app.search.payload import _expand_unit_bodies
    from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT, rest_mark

    def term() -> Any:
        h = _hit("glossary/ttl", 0.9, text="TTL: " + "the time a row lives. " * 1000, ns="ns")
        h.governed = True
        h._row_identity = (SHARED_AGENT, "-", "-")
        return h

    searched = term()
    settled = MemorySearchInput(org="o", namespace="ns", agent="*", query="q", bodies="unit")
    asyncio.run(_expand_unit_bodies([searched], settled))
    assert searched.body_truncated is True and searched.next == LARGER_BUDGET_NEXT

    async def handle(inp: MemorySearchInput) -> MemorySearchOutput:
        queried = term()
        await _expand_unit_bodies([queried], inp)  # the input search.query's memory leg sent
        out = MemorySearchOutput(results=[queried], embedding_model="fake")
        out._settled_input = inp
        return out

    _stub_loom_search_legs(monkeypatch, [])
    monkeypatch.setattr(search, "handle_memory_search", handle)
    payload = _sections([], namespace_scope="this", bodies="unit")
    (row,) = payload["memory"]["results"]
    assert row["body_truncated"] is True and row["next"] == "" and rest_mark(row) == " [cut here]"
    assert payload["memory"]["reader_block"].endswith(" [cut here]")


def test_search_query_names_no_call_for_a_governed_definition_on_a_later_page(
    search_state, monkeypatch
):
    """A later page reads its governed definitions' bodies again under `unit`; under
    search.query, whose search names no larger budget on any page, a definition over the
    budget ends with the mark alone."""
    from server.memory.app import search_pages as sp
    from server.memory.app.search import term_leg
    from server.memory.domain.cut_mark import rest_mark

    term = _hit("glossary/ttl", 0.9, text="TTL: " + "the time a row lives. " * 1000, ns="ns")
    term.governed = True
    term._row_identity = (SHARED_AGENT, "-", "-")
    content = sp.encode_page(
        query="q",
        top_k=1,
        candidates_total=1,
        tail=[term],
        namespaces_searched=["ns"],
        namespaces_skipped=[],
    )

    async def load_page(*a: Any, **k: Any) -> dict[str, Any]:
        return json.loads(content)

    async def refresh_parked(org: str, ns: str, query: str, hits: list[Any], **_: Any) -> Any:
        return hits  # the definition still served as parked

    monkeypatch.setattr(sp, "load_page", load_page)
    monkeypatch.setattr(term_leg, "refresh_parked", refresh_parked)
    _stub_loom_search_legs(monkeypatch, [])
    page = sp.make_handle(sp.page_blob_key(content), 0)
    payload = _sections([], page=page, namespace_scope="this", top_k=1, bodies="unit")
    (row,) = payload["memory"]["results"]
    assert row["memory_key"] == "glossary/ttl" and row["body_truncated"] is True
    assert row["next"] == "" and rest_mark(row) == " [cut here]"


def test_a_later_page_names_a_larger_budget_only_where_the_largest_budget_serves_whole(
    search_state, monkeypatch
):
    """memory.search on a later page reads its governed definitions' bodies again and names
    the larger budget for one the default budget cuts and the largest serves whole; one
    past the largest budget keeps its cut clip and names no call."""
    from server.memory.app import search_pages as sp
    from server.memory.app.search import term_leg
    from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT
    from server.memory.domain.excerpt import EXCERPT_LIMIT

    def term(key: str, text: str) -> Any:
        h = _hit(key, 0.9, text=text, ns="ns")
        h.governed = True
        h._row_identity = (SHARED_AGENT, "-", "-")
        return h

    reached = term("glossary/ttl", "TTL: " + "the time a row lives. " * 1000)  # 5,501 tokens
    past = term("glossary/arr", "ARR: " + "x" * 130_000)  # 32,501 tokens
    content = sp.encode_page(
        query="q",
        top_k=2,
        candidates_total=2,
        tail=[reached, past],
        namespaces_searched=["ns"],
        namespaces_skipped=[],
    )

    async def load_page(*a: Any, **k: Any) -> dict[str, Any]:
        return json.loads(content)

    async def refresh_parked(org: str, ns: str, query: str, hits: list[Any], **_: Any) -> Any:
        return hits  # the definitions still served as parked

    monkeypatch.setattr(sp, "load_page", load_page)
    monkeypatch.setattr(term_leg, "refresh_parked", refresh_parked)
    out = _search(page=sp.make_handle(sp.page_blob_key(content), 0), top_k=2, bodies="unit")
    rows = {r.memory_key: r for r in out.results}
    assert rows["glossary/ttl"].body_truncated and rows["glossary/ttl"].next == LARGER_BUDGET_NEXT
    assert rows["glossary/arr"].body_truncated and rows["glossary/arr"].next == ""
    assert all(len(r.content_excerpt) <= EXCERPT_LIMIT for r in rows.values())
    assert (out.bodies_returned, out.bodies_elided, out.tokens_returned) == (0, 2, 0)


def test_a_retry_row_the_parent_has_no_budget_for_is_served_short_with_its_clip(monkeypatch):
    """The iterative retry's pass is merged into its parent, which reads every row it
    serves. The retry reads no body, so a row it served that the parent's own rows leave
    no budget for keeps its clip, marked short with the call that reads it, and the parent
    counts none of its tokens."""
    import server.memory.store as repo
    from server.memory.app.search.payload import _expand_unit_bodies

    async def bodies(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        return [
            SimpleNamespace(memory_key=k, value=f"{k}: " + "word " * 200, sensitivity="")
            for k in keys
        ]

    monkeypatch.setattr(repo, "get_many_by_keys", bodies)
    own, merged = _hit("release/plan", 0.7, ns="ns"), _hit("release/checklist", 0.6, ns="ns")
    own._row_identity = merged._row_identity = ("release-bot", "-", "s1")
    parent = MemorySearchInput(
        org="o", namespace="ns", agent="a", query="q", bodies="unit", body_budget_tokens=300
    )
    retry = parent.model_copy(update={"query": "q2", "_pass_depth": 1, "_merged_into_parent": True})
    asyncio.run(_expand_unit_bodies([merged], retry))
    counts = asyncio.run(_expand_unit_bodies([own, merged], parent))
    assert (merged.content_excerpt, merged.body_truncated) == ("text of release/checklist", True)
    assert merged.next == (
        'memory.get(namespace="ns", memory_key="release/checklist", agent="release-bot", '
        'session_id="s1")'
    )
    assert counts == (1, 1, len("release/plan: " + "word " * 200) // 4)


# Rows whose call the text around it would break: context.pack cites a row with a source
# resource `memory:<ns>/<key>#<resource>`, `escape_data` writes `<` and `>` as entities, and
# `one_item` breaks a line at U+2028.
_ROWS_TO_FOLLOW = {
    "resource": ("pr/7", ("pr-bot", "-", "s1"), "https://github.com/x/y/pull/7"),
    "angle-brackets": ("pr/8", ("pr-bot", "<u>", "-"), ""),
    "line-separator": ("pr/9\N{LINE SEPARATOR}x", ("pr-bot", "-", "-"), ""),
}
_PACK_CALL = re.compile(r" \[cut here: (memory\.get\(.+\)) reads the whole record\]$", re.M)


def _pack_of(search_state: Any, monkeypatch: Any, case: str) -> Any:
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    async def no_procedures(inp: Any) -> Any:
        return SimpleNamespace(matches=[])

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", no_procedures)
    key, identity, resource = _ROWS_TO_FOLLOW[case]
    hit = _svc(key, 0.60, "kind:summary", text=LONG_SUMMARY)
    search_state.hits_by_ns["ns"] = [replace(hit, identity=identity, source_resource_id=resource)]
    return asyncio.run(
        handle_context_pack(
            ContextPackInput(
                org="o",
                namespace="ns",
                agent="claude-code",
                query="lightweight update of TTL columns",
                only_sections=["memories"],
            )
        )
    )


@pytest.mark.parametrize("case", list(_ROWS_TO_FOLLOW))
def test_the_call_a_pack_line_ends_with_names_its_row_as_stored(search_state, monkeypatch, case):
    """Each value the call names, read back as JSON, is the row's: the text around the
    call leaves it whole."""
    key, (agent, user_id, session_id), _ = _ROWS_TO_FOLLOW[case]
    found = _PACK_CALL.search(_pack_of(search_state, monkeypatch, case).rendered)
    assert found, case
    named = {n: json.loads(v) for n, v in re.findall(r'(\w+)=("(?:[^"\\]|\\.)*")', found[1])}
    want = {"namespace": "ns", "memory_key": key, "agent": agent, "user_id": user_id}
    want |= {"session_id": session_id}
    assert named == {n: v for n, v in want.items() if v != "-"}, found[1]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("case", list(_ROWS_TO_FOLLOW))
def test_the_plugins_keep_the_call_a_pack_line_ends_with(search_state, monkeypatch, case, tmp_path):
    """Cutting the pack's line to a smaller cap, each coding plugin's per-prompt recall
    ends it with the pack's call, not with the key alone, which can read another row."""
    pack = _pack_of(search_state, monkeypatch, case)
    found = _PACK_CALL.search(pack.rendered)
    assert found, case
    root = pathlib.Path(__file__).resolve().parents[2]
    for plugin in ("claude-code-plugin", "codex-plugin"):
        lib = (root / "integrations" / plugin / "lib" / "prompt-recall.mjs").as_uri()
        script = (
            f"import {{ renderRecall }} from {json.dumps(lib)};"
            "let res = ''; for await (const chunk of process.stdin) res += chunk;"
            "process.stdout.write(renderRecall(JSON.parse(res), [], { maxChars: 560 }).text);"
        )
        out = subprocess.run(
            [shutil.which("node") or "node", "--input-type=module", "-e", script],
            input=pack.model_dump_json(),
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "HOME": str(tmp_path)},  # its recall key, not the user's
        ).stdout
        assert f" ...[cut here: {found[1]} reads the whole record]" in out, (plugin, out)


def test_context_pack_serves_a_summary_by_its_head(search_state, monkeypatch):
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    async def no_procedures(inp: Any) -> Any:
        return SimpleNamespace(matches=[])

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", no_procedures)
    search_state.hits_by_ns["ns"] = [_svc("pr/136432", 0.60, "kind:summary", text=LONG_SUMMARY)]
    pack = asyncio.run(
        handle_context_pack(
            ContextPackInput(
                org="o",
                namespace="ns",
                agent="claude-code",
                query="lightweight update of TTL columns",
                only_sections=["memories"],
            )
        )
    )
    assert "PR#136432" in pack.rendered
    assert "changes " * 30 not in pack.rendered
    # the line says the record goes on, and the call that reads it
    assert (
        '… [cut here: memory.get(namespace="ns", memory_key="pr/136432") reads the whole record]'
        in (pack.rendered)
    )
