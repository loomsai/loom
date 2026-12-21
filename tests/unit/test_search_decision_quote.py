"""A decision hit in `search.query`'s memory section says where its outcome quote was said:
the quoted document's title, the speaker, the said time, the offset and the link, and the
`knowledge.get` that reads the document, without the quoted words. Served only on the
first page and only where the caller reads the quoted document; `memory.search` reads no
quoted document and answers as it did.

The memory section runs for real over hits the guidance step decorates for real, with the
lineage edges, the quoted documents' facts, the grants and the review records scripted.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.loom_search.fanout as fanout
from server.knowledge.app.discussion_reads import ItemFacts
from server.memory.api.models_loom_search import SearchOutput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app import decision_trust, search_pages
from server.memory.app import search as memory_search
from server.memory.app.search import guidance, pg_validation
from server.memory.app.search.payload import _get_call
from server.memory.domain.lineage import EXTRACTOR_AGENT, CheckFlag, LineageEdge, Quote
from server.memory.store import decision_reviews
from server.transport.lean_results import lean_search_result
from tests.unit._search_plan import NO_DEADLINE, search_plan

# The caller's home namespace, the quoted documents', and the scoped repository's.
ORG, HOME, OTHER, REPO = "acme", "team", "calls", "code-acme"
KEY, REPO_KEY = "beta-ship-day", "export-retries"
URI = "recording://meetings/2026-11-03/weekly"
SAID = datetime(2026, 11, 3, 14, 12, 34, tzinfo=UTC)
TITLE = "Weekly planning 2026-11-03"
RECORDING = "https://meet.example.com/rec/weekly"
QUOTE = Quote(
    text="We ship the beta on Friday.",
    turn_id=4,
    speaker="Ben",
    offset_start_ms=754_000,
    offset_end_ms=760_000,
    said_at=SAID,
    permalink="",
    recording_file=1,
)
SHA = "a" * 64


def _facts(title: str = TITLE) -> ItemFacts:
    return ItemFacts(
        source_uri=URI,
        revision=2,
        title=title,
        topic="Weekly",
        item_time=None,
        source_name="calls",
        source_link="https://docs.example.com/weekly",
        recording_link=RECORDING,
        participant_emails=frozenset({"ben@example.com"}),
        recording_files=1,
    )


def _edge(doc_ns: str, ns: str = HOME, key: str = KEY) -> LineageEdge:
    """The lineage edge of the decision `key` in `ns`, mined from the meeting in `doc_ns`."""
    return LineageEdge(
        org=ORG,
        key=(ns, EXTRACTOR_AGENT, "-", "-", key),
        doc_namespace=doc_ns,
        source_uri=URI,
        memory_id=f"id-{key}",
        section="Weekly/10:00–15:00: Ship day",
        doc_revision=2,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=(QUOTE,),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="p",
    )


def _hit(key: str = KEY, *, agent: str = EXTRACTOR_AGENT, memory_type: str = "decision") -> Any:
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type=memory_type,  # type: ignore[arg-type]
        content_excerpt="We ship the beta on Friday.",
        distance=0.1,
        similarity=0.9,
        rank_score=0.9,
        version=3,
        source_resource_id=f"knowledge:{OTHER}/{URI}#Weekly",
    )
    hit._row_identity = (agent, "-", "-")
    hit._row_content_sha256 = SHA
    hit._row_tags = ()
    return hit


def _head(key: str) -> dict[str, Any]:
    return {
        "memory_id": f"id-{key}",
        "version": 3,
        "status": "active",
        "source_class": "extracted",
        "source_trace": "",
        "source_resource_id": f"knowledge:{OTHER}/{URI}#Weekly",
        "requires_review": 0,
        "actor": "process:loom-decisions",
        "pinned": False,
        "verified_by": "",
        "verified_sha256": "",
        "verified_at": None,
        "content_sha256": SHA,
        "tags": [],
        "files": [],
    }


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The guidance step's reads, scripted: the heads of the served rows, the decisions'
    lineage edges, the quoted documents' facts (each call recorded, `facts_delay_s` before
    answering), whether the caller reads the quoted document's namespace, and no review
    record."""
    state = SimpleNamespace(
        edges={}, facts={(OTHER, URI): _facts()}, readable=True, facts_calls=[], facts_delay_s=0
    )

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {k: _head(k[-1]) for k in keys}

    async def edges_of_decisions(org: str, keys: list[Any]) -> dict[Any, list[LineageEdge]]:
        return {k: state.edges[k] for k in keys if k in state.edges}

    async def item_facts(org: str, ns: str, uris: list[str]) -> dict[str, ItemFacts]:
        state.facts_calls.append((ns, sorted(uris)))
        await asyncio.sleep(state.facts_delay_s)
        return {u: f for (n, u), f in state.facts.items() if n == ns and u in uris}

    async def row_reach(org: str, ns: str, role: Any) -> bool:
        return state.readable

    async def records_of(org: str, pairs: Any, **_: Any) -> decision_reviews.RecordsRead:
        return decision_reviews.RecordsRead({}, frozenset())

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(decision_trust, "guidance_heads", heads)
    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(decision_trust.discussion_reads, "item_facts", item_facts)
    monkeypatch.setattr(decision_trust, "row_reach", row_reach)
    monkeypatch.setattr(decision_trust.decision_reviews, "records_of", records_of)
    state.edges[(HOME, EXTRACTOR_AGENT, "-", "-", KEY)] = [_edge(OTHER)]
    return state


@pytest.fixture
def memory_leg(monkeypatch: pytest.MonkeyPatch, reads: SimpleNamespace) -> SimpleNamespace:
    """The memory section's searches, its repository-decisions pass and its merge run for
    real over `hits` in the home namespace and `repo_hits` in the repository's, each
    decorated by the real guidance step under the input the section sends; a page is
    served by memory.search's own page path. Each input is recorded in `inputs`."""
    leg = SimpleNamespace(hits=[_hit()], repo_hits=[], inputs=[], timeout_s=guidance.MARK_TIMEOUT_S)
    serve_page = memory_search.handle_memory_search

    async def memory(inp: MemorySearchInput) -> MemorySearchOutput:
        leg.inputs.append(inp)
        if inp.page:
            return await serve_page(inp)
        hits = leg.repo_hits if inp.namespace == REPO else leg.hits
        decorated = await guidance.attach_search_guidance(inp, hits, timeout_s=leg.timeout_s)
        out = MemorySearchOutput(results=decorated, embedding_model="fake")
        out._settled_input = inp
        return out

    async def no_credit(*_: Any) -> None:
        return None

    async def namespaces(org: str, ns: str, *_: Any) -> tuple[list[str], list[str]]:
        return [ns], []

    async def on_line(*_: Any) -> None:
        return None

    monkeypatch.setattr(memory_search, "handle_memory_search", memory)
    monkeypatch.setattr("server.memory.app.search.telemetry.credit_merged_hits", no_credit)
    monkeypatch.setattr(fanout, "drop_off_line_search_hits", on_line)
    monkeypatch.setattr(fanout, "request_scope", lambda: SimpleNamespace(narrowed=False))
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", namespaces)
    monkeypatch.setattr("server.memory.app.loom_search.answer_first.precision_floor", lambda: 0.0)
    return leg


def _memory_hits(*, repo_namespace: str = "", page: str = "") -> list[dict[str, Any]]:
    """The memory section's hits as `search.query` answers over HTTP, under a code scope
    naming `repo_namespace`, for the parked `page`."""
    plan = asyncio.run(
        search_plan(
            org=ORG,
            namespace=HOME,
            query="when do we ship the beta",
            namespace_scope="this",
            sections=["memory"],
            repo_namespace=repo_namespace,
            page=page,
        )
    )
    payload, _ = asyncio.run(fanout.search_sections(plan, NO_DEADLINE))
    payload.pop(fanout.SERVED_MEMORY_HITS)
    payload.pop(fanout.SERVED_APPLIED)
    out = SearchOutput.model_validate(payload).model_dump(mode="json")
    hits: list[dict[str, Any]] = out["memory"]["results"]
    return hits


def test_a_meeting_decision_says_where_its_quote_was_said(memory_leg: SimpleNamespace) -> None:
    """Fails when a readable meeting decision's hit lacks the quoted document's title, the
    speaker, the said time, the offset or the recording link, when its `next` is not the
    read of the quoted document, or when it carries the quoted words."""
    (hit,) = _memory_hits()
    assert memory_leg.inputs[0]._serve_quotes is True
    assert hit["origin"] == "meeting"
    assert hit["quote"] == {
        "source_title": TITLE,
        "speaker": "Ben",
        "said_at": "2026-11-03T14:12:34Z",
        "offset_start_ms": 754_000,
        "recording_file": 1,
        "offset_text": "12:34 into the recording",
        "link": RECORDING,
        "link_kind": "recording",
        "next": {"op": "knowledge.get", "arguments": {"source_uri": URI, "namespace": OTHER}},
    }
    assert QUOTE.text not in str(hit["quote"])


def test_a_document_the_caller_cannot_read_serves_no_quote(
    memory_leg: SimpleNamespace, reads: SimpleNamespace
) -> None:
    """Fails when a caller who reads the decision but not the quoted document's namespace
    is served a `quote` key or anything of the document, or when the rest of the hit
    differs from what a reader of both is served: its absence counts nothing. (A check
    flag on a later recording file reads otherwise for the two, as memory.get serves it:
    the next test.)"""
    (readable,) = _memory_hits()
    reads.readable = False
    (hidden,) = _memory_hits()
    assert "quote" not in hidden and TITLE not in str(hidden)
    assert hidden == {k: v for k, v in readable.items() if k != "quote"}
    # The facts of a namespace the caller cannot read are not read either.
    assert reads.facts_calls == [(OTHER, [URI])]


def test_a_check_flag_names_the_file_count_only_to_a_reader_of_the_document(
    memory_leg: SimpleNamespace, reads: SimpleNamespace
) -> None:
    """Fails when a check flag of a decision quoted from the second of a meeting's two
    recording files reads otherwise than memory.get serves it: with the file count to a
    reader of the document, whose facts the quote read gives it, and without it to a
    reader of the decision alone; or when anything else of the hit but the quote differs
    between the two."""
    flag = CheckFlag("number", "Friday", "outcome", None, 20, 26, 5_000, SAID, "")
    second = replace(QUOTE, recording_file=2)
    edge = replace(_edge(OTHER), quotes=(second,), check_flags=(flag,))
    reads.edges[(HOME, EXTRACTOR_AGENT, "-", "-", KEY)] = [edge]
    reads.facts[(OTHER, URI)] = replace(_facts(), recording_files=2)
    (readable,) = _memory_hits()
    reads.readable = False
    (hidden,) = _memory_hits()
    assert readable["quote"]["offset_text"] == "12:34 into recording 2 of 2"
    assert [f["offset_text"] for f in readable["check_flags"]] == ["0:05 into recording 2 of 2"]
    assert [f["offset_text"] for f in hidden["check_flags"]] == ["0:05 into recording 2"]

    def rest(hit: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in hit.items() if k not in ("quote", "check_flags")}

    assert rest(hidden) == rest(readable)


def test_a_repository_decision_merged_into_the_section_says_where_it_was_said(
    memory_leg: SimpleNamespace, reads: SimpleNamespace
) -> None:
    """Fails when a decision of the scoped repository's namespace, which the memory
    section's repository-decisions pass merges into its hits, is searched without the
    quote read or served without its `quote`."""
    memory_leg.repo_hits = [_hit(REPO_KEY)]
    reads.edges[(REPO, EXTRACTOR_AGENT, "-", "-", REPO_KEY)] = [_edge(OTHER, REPO, REPO_KEY)]
    home, merged = _memory_hits(repo_namespace=REPO)
    assert [i.namespace for i in memory_leg.inputs] == [HOME, REPO]
    assert all(i._serve_quotes for i in memory_leg.inputs)
    assert (home["memory_key"], merged["memory_key"], merged["namespace"]) == (KEY, REPO_KEY, REPO)
    assert merged["quote"] == home["quote"]


def test_a_recorded_decision_and_a_hit_that_is_no_decision_carry_no_quote(
    memory_leg: SimpleNamespace,
) -> None:
    memory_leg.hits = [_hit("rollout-owner", agent="agent-a"), _hit(memory_type="semantic")]
    recorded, plain = _memory_hits()
    assert recorded["origin"] == "recorded" and "quote" not in recorded
    assert "origin" not in plain and "quote" not in plain


def test_memory_search_reads_no_quoted_document_and_answers_as_it_did(
    reads: SimpleNamespace,
) -> None:
    """Fails when `memory.search`, whose input never asks for quotes, reads a quoted
    document's facts, or when a hit whose quote was read dumps otherwise than one whose
    quote was not: the quote rides off the wire until the memory section serves it."""
    plain_input = MemorySearchInput(org=ORG, namespace=HOME, query="ship day")
    (plain,) = asyncio.run(guidance.attach_search_guidance(plain_input, [_hit()]))
    assert reads.facts_calls == [] and plain._quote is None and plain.origin == "meeting"
    quoted_input = MemorySearchInput(org=ORG, namespace=HOME, query="ship day")
    quoted_input._serve_quotes = True
    (quoted,) = asyncio.run(guidance.attach_search_guidance(quoted_input, [_hit()]))
    assert reads.facts_calls == [(OTHER, [URI])] and quoted._quote.quote_source == (OTHER, URI)
    assert quoted.model_dump_json() == plain.model_dump_json()


def test_past_the_guidance_timeout_the_hit_is_served_without_its_quote(
    memory_leg: SimpleNamespace, reads: SimpleNamespace
) -> None:
    """Fails when a facts read past the guidance step's bound fails the section or serves
    a quote without the document's facts."""
    reads.facts_delay_s = 1.0
    memory_leg.timeout_s = 0.05
    (hit,) = _memory_hits()
    assert hit["memory_key"] == KEY and hit["origin"] == "meeting"
    assert "quote" not in hit


def test_a_long_title_is_cut(memory_leg: SimpleNamespace, reads: SimpleNamespace) -> None:
    reads.facts[(OTHER, URI)] = replace(_facts(), title="t" * 400)
    (hit,) = _memory_hits()
    assert hit["quote"]["source_title"] == "t" * 200


def test_a_later_page_serves_the_decision_without_its_quote(
    memory_leg: SimpleNamespace, reads: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `search.query`'s later page of the memory section, which memory.search
    serves from the parked tail, reads a quoted document's facts or serves a `quote`, when
    the decision's hit loses its `next`, the memory.get that reads the decision with its
    quote, or when the field's description does not say it is served on the first page
    only and which read serves the quote on every page."""
    # A decision whose body the first page cut: its `next` reads it whole.
    cut = _hit()
    cut.body_truncated = True
    cut.next = _get_call(cut, MemorySearchInput(org=ORG, namespace=HOME, query="q"))
    content = search_pages.encode_page(
        query="when do we ship the beta",
        top_k=5,
        candidates_total=6,
        tail=[cut],
        namespaces_searched=[HOME],
        namespaces_skipped=[],
    )

    async def load_page(*_: Any, **__: Any) -> dict[str, Any]:
        return dict(json.loads(content))

    async def fresh(_org: str, _ns: str, hits: list[Any]) -> list[bool]:
        return [False] * len(hits)

    monkeypatch.setattr(search_pages, "load_page", load_page)
    monkeypatch.setattr(pg_validation, "stale_flags", fresh)
    (hit,) = _memory_hits(page=search_pages.make_handle(search_pages.page_blob_key(content), 0))
    assert memory_leg.inputs[0].page and memory_leg.inputs[0]._serve_quotes
    assert hit["memory_key"] == KEY and hit["origin"] == "meeting" and "quote" not in hit
    assert hit["next"].startswith("memory.get(") and f'memory_key="{KEY}"' in hit["next"]
    assert reads.facts_calls == []
    schema = SearchOutput.model_json_schema()["$defs"]["SearchSectionHit"]
    described = schema["properties"]["quote"]["description"]
    assert "first page only" in described and "memory.get" in described


def test_mcp_leaves_out_what_a_decision_hit_says_twice_or_by_default() -> None:
    """Fails when a decision hit reaches an MCP client with a confirmation flag or a quote
    value at its default (a chat quote's recording file and offset), with the offset its
    `offset_text` says, or without a recording file that is not at its default; or when
    `explain` loses any of them, with a `why` per hit or without."""
    read = {"op": "knowledge.get", "arguments": {"source_uri": URI, "namespace": OTHER}}
    chat = {
        "source_title": "#launch thread",
        "speaker": "Ana",
        "said_at": SAID,
        "offset_start_ms": None,
        "recording_file": 0,
        "offset_text": "",
        "link": "https://chat.example.com/archives/C1/p2",
        "link_kind": "chat",
        "next": read,
    }
    meeting = {
        "source_title": TITLE,
        "speaker": "Ben",
        "said_at": SAID,
        "offset_start_ms": 754_000,
        "recording_file": 1,
        "offset_text": "12:34 into the recording",
        "link": RECORDING,
        "link_kind": "recording",
        "next": read,
    }
    unconfirmed = {
        "state": "unconfirmed",
        "process_checked": False,
        "stale_review": False,
        "needs_evidence": False,
    }
    elsewhere = f"knowledge:{OTHER}/doc://notes/launch#Decisions"
    hits = [
        {"memory_key": "launch", "source_resource_id": elsewhere, "quote": chat},
        {
            "memory_key": KEY,
            "confirmation": unconfirmed,
            "source_resource_id": f"knowledge:{OTHER}/{URI}#Weekly",
            "quote": meeting,
        },
    ]
    payload = {"memory": {"results": hits}}
    lean_chat, lean_meeting = lean_search_result(payload, {"query": "q"}, HOME)["memory"]["results"]
    assert lean_chat == {
        "memory_key": "launch",
        "source_resource_id": elsewhere,
        "quote": {
            k: chat[k] for k in ("source_title", "speaker", "said_at", "link", "link_kind", "next")
        },
    }
    assert lean_meeting == {
        "memory_key": KEY,
        "confirmation": {"state": "unconfirmed"},
        "quote": {k: v for k, v in meeting.items() if k != "offset_start_ms"},
    }
    explain = {"query": "q", "explain": True}
    assert lean_search_result(payload, explain, HOME)["memory"]["results"] == hits
    # MCP explains a search with a `why` per hit: only the empty values are left out.
    noted = lean_search_result(payload, explain, HOME, lambda h: "note")
    why_chat, why_meeting = noted["memory"]["results"]
    assert why_meeting == {**hits[1], "why": "note"}
    set_values = {k: v for k, v in chat.items() if v not in (None, "")}
    assert why_chat == {**hits[0], "quote": set_values, "why": "note"}


THREAD, SPEC = "chat://C1/1796306640.000100", "doc://spec"
TURN = {"offset_text": "12:34 into the recording"}


@pytest.mark.parametrize(
    ("next_uri", "cited", "quote", "kept"),
    [
        pytest.param(URI, f"{URI}#Weekly", TURN, False, id="meeting-turn"),
        pytest.param(THREAD, f"{THREAD}#", {"link_kind": "chat"}, False, id="no-section"),
        pytest.param(URI, f"{URI}#Weekly/10:00–15:00: Ship day", {}, True, id="turnless-meeting"),
        pytest.param(SPEC, f"{SPEC}#Design/Retries", {}, True, id="document"),
        pytest.param(URI, f"{SPEC}#Design", TURN, True, id="another-document"),
    ],
)
def test_mcp_keeps_a_citation_that_says_more_than_the_quote(
    next_uri: str, cited: str, quote: dict[str, Any], kept: bool
) -> None:
    """Fails when a decision hit over MCP leaves out a `source_resource_id` whose section
    heading is the only place the hit names inside the document (a document's section, the
    window of a meeting quote with no turn) or that cites another document than the one
    its quote's `next` reads, or keeps one that says no more than the quote: an empty
    heading, or a heading over a quote whose `offset_text` places the decision."""
    rid = f"knowledge:{OTHER}/{cited}"
    read = {"op": "knowledge.get", "arguments": {"source_uri": next_uri, "namespace": OTHER}}
    hit = {"memory_key": KEY, "source_resource_id": rid, "quote": {**quote, "next": read}}
    payload = {"memory": {"results": [hit]}}
    (served,) = lean_search_result(payload, {"query": "q"}, HOME)["memory"]["results"]
    assert served.get("source_resource_id") == (rid if kept else None)
    assert served["quote"] == hit["quote"]
