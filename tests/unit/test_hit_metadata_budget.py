"""A document hit's metadata in the default MCP rendering stays within 600 characters per
hit at the 95th percentile, in every content class: pages, chat threads, meeting
transcripts, tickets with many commenters, repository files and pushed table rows, 20
variants each, through `loom_search` and through `knowledge.search` called by name. So
does a `loom_search` memory hit of a decision mined from a meeting or a chat thread, the
quote it carries included.

The count is the compact JSON of every key of the hit but those `NOT_METADATA` names: its
body, the address a reader passes back, its reading advice, a meeting's or chat's turns
and the search row's own bookkeeping. A key added to hits later counts unless it is named
there.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.evidence import AuthorRef, SyncedFrom, TextRange, hit_ref
from server.core.read_envelope import NextCall
from server.knowledge.api.models_discussion import DiscussionHit, Turn
from server.knowledge.api.models_knowledge import _SearchHit
from server.memory.api.models_loom_search import DecisionQuoteHit
from server.memory.api.models_search import _MemorySearchHit
from server.memory.domain.lineage import EXTRACTOR_AGENT, citation_prefix
from server.memory.domain.quote_turns import quote_offset_text
from server.memory.domain.review_state import Confirmation, ConfirmedBy
from server.memory.domain.use_guidance import document_guidance, with_lifecycle
from server.transport.lean_results import lean_search_result, mcp_op_result

BUDGET = 600
VARIANTS = 20
# The keys of a hit the budget does not count; every other key counts.
NOT_METADATA = frozenset(
    {
        # The body: the passage's text and the heading it sits under, a memory's text.
        "content",
        "snippet",
        "span",
        "section",
        "content_excerpt",
        # The address a reader passes back to read the hit whole or around it, a memory's
        # key.
        "source_uri",
        "namespace",
        "ref",
        "text_range",
        "memory_key",
        # The reading advice, and a meeting's or chat's cited turns.
        "use_guidance",
        "discussion",
        # The search row's own bookkeeping: its scores, writer, origin class and revision.
        "similarity",
        "score",
        "rank_score",
        "source",
        "agent",
        "source_class",
        "revision",
        "version_text",
    }
)
HOME = "team"
AT = datetime(2026, 11, 3, 14, 4, tzinfo=UTC)
PEOPLE = ("Ana Lima", "Bo Chen", "Chidi Okafor", "Dana Weiss", "Eli Novak", "Farah Haddad")
WORDS = "release freeze rollback staging canary schema migration window owner".split()


def _title(i: int, lead: str) -> str:
    """A title of 2 to 9 words after `lead`."""
    return " ".join([lead, *(WORDS[(i + k) % len(WORDS)] for k in range(2 + i % 8))])


def _hit(i: int, uri: str, title: str, **fields: Any) -> _SearchHit:
    """A hit as a search at default options fills it: a current document, in another
    namespace than the caller's home on every fifth variant, graded on every seventh,
    created at a known time on all but every sixth, reranked on every ninth."""
    namespace = "team-runbooks" if i % 5 == 0 else HOME
    synced = fields.get("synced_from")
    guidance = with_lifecycle(
        document_guidance("imported" if synced else "asserted", "fresh" if synced else ""),
        "current",
        None,
        [],
    )
    content = " ".join(WORDS) * (1 + i % 3)
    hit = _SearchHit(
        use_guidance=guidance,
        source_uri=uri,
        chunk_idx=i % 4,
        content=content,
        tags=["source:sync", f"created:2026-{1 + i % 12:02d}"],
        distance=0.42,
        similarity=0.58,
        namespace=namespace,
        ingested_at=AT,
        title=title,
        section_path=[title],
        section=title,
        source_class="imported" if synced else "asserted",
        revision=1 + i % 3,
        **fields,
    )
    hit.ref = hit_ref(namespace, uri, hit.chunk_idx, hit.revision)
    hit.created_at = None if i % 6 == 0 else (AT - timedelta(days=i)).isoformat()
    hit.authority = "primary" if i % 7 == 0 else "unrated"
    hit.matched_by = ["literal", "words", "meaning"][i % 3 :]
    start = 400 * i
    hit.text_range = TextRange(
        char_start=start, char_end=start + len(content), line_start=1 + 9 * i, line_end=4 + 9 * i
    )
    hit.ranked_by = "rerank:builtin:local" if i % 9 == 0 else "fusion"
    hit.next = NextCall(op="knowledge.get", arguments={"source_uri": uri, "namespace": namespace})
    return hit


def _authors(
    passages: int, link: Callable[[int], str], people: int = len(PEOPLE)
) -> dict[str, Any]:
    """The locator of a hit citing `passages` passages of up to `people` people, the k-th
    at `link(k)`."""
    listed = [
        AuthorRef(
            name=PEOPLE[k % people],
            at=(AT + timedelta(minutes=k)).isoformat(),
            permalink=link(k),
        ).model_dump()
        for k in range(passages)
    ]
    return {"authors": listed, "authors_total": passages}


def _chat_link(i: int) -> Callable[[int], str]:
    return lambda k: f"https://chat.example.com/archives/C0{i:02d}/p17963066{k:05d}"


def _discussion(kind: str, title: str, passages: int) -> DiscussionHit:
    turns = [
        Turn(
            turn_id=k + 1,
            speaker=PEOPLE[k % len(PEOPLE)],
            said_at=AT + timedelta(minutes=k),
            char_start=60 * k,
            char_end=60 * k + 58,
        )
        for k in range(passages)
    ]
    return DiscussionHit(
        kind=kind,  # type: ignore[arg-type]
        title=title,
        time_precision="turn",
        turns=turns[:1] + turns[-1:],
        turn_count=passages,
        speakers=list(dict.fromkeys(t.speaker for t in turns)),
    )


def page(i: int) -> _SearchHit:
    title = _title(i, "Runbook:")
    return _hit(
        i,
        f"pages://space/ops/{i:04d}-{title.split()[1]}",
        title,
        source_link=f"https://wiki.example.com/ops/{i:04d}",
        source_modified_at=(AT - timedelta(hours=i)).isoformat(),
        synced_from=SyncedFrom(
            name="wiki", kind="pages", document_id=f"page-{i:04d}", synced_at=AT.isoformat()
        ),
        locator={
            "authors": [AuthorRef(name=PEOPLE[i % len(PEOPLE)]).model_dump()],
            "authors_total": 1,
        },
    )


def chat_thread(i: int) -> _SearchHit:
    passages = 2 + i  # up to 21: past `knowledge_hit_authors_max` on the last variant
    title = f"#ops · thread started 14:{i:02d} UTC · 3 Nov 2026"
    locator = _authors(min(passages, 20), _chat_link(i))
    locator["authors_total"] = passages
    return _hit(
        i,
        f"slack://T0EXAMPLE/C0{i:02d}EXAMPLE/1796306640.{i:06d}",
        title,
        source_modified_at=(AT + timedelta(minutes=passages)).isoformat(),
        synced_from=SyncedFrom(
            name="chat",
            kind="slack",
            document_id=f"C0{i:02d}EXAMPLE/1796306640.{i:06d}",
            synced_at=AT.isoformat(),
        ),
        discussion=_discussion("chat", title, passages),
        locator=locator,
    )


def transcript(i: int) -> _SearchHit:
    passages = 3 + i % 12
    title = f"Weekly {_title(i, 'sync:')}"
    locator = _authors(passages, _chat_link(i))
    for author in locator["authors"]:
        author["permalink"] = None  # a recording's turns have no link of their own
    return _hit(
        i,
        f"recording://meetings/2026-11-{1 + i % 28:02d}/{i:04d}",
        title,
        source_link=f"https://meet.example.com/rec/{i:04d}",
        synced_from=SyncedFrom(
            name="meetings", kind="recording", document_id=f"rec-{i:04d}", synced_at=""
        ),
        discussion=_discussion("meeting", title, passages),
        locator=locator,
    )


def ticket(i: int) -> _SearchHit:
    """An issue whose passages are its description and 2 to 11 comments, by up to four
    people."""
    title = f"ENG-{1000 + i}: {_title(i, 'Fix')}"
    link = f"https://tracker.example.com/acme/issue/ENG-{1000 + i}"
    return _hit(
        i,
        f"linear://acme/issue/ENG-{1000 + i}",
        title,
        source_link=link,
        source_modified_at=(AT - timedelta(days=i % 5)).isoformat(),
        synced_from=SyncedFrom(
            name="issues", kind="linear", document_id=f"ENG-{1000 + i}", synced_at=AT.isoformat()
        ),
        locator=_authors(3 + i % 10, lambda k: f"{link}#comment-{k}", people=4),
    )


def repository_file(i: int) -> _SearchHit:
    path = f"docs/{WORDS[i % len(WORDS)]}/{_title(i, 'guide').replace(' ', '-')}.md"
    return _hit(
        i,
        f"repo://r-{i % 3}/main/{path}",
        path.rsplit("/", 1)[1],
        synced_from=SyncedFrom(name=f"repo:r-{i % 3}", kind="repo_file"),
        locator={"line_start": 1 + 9 * i, "line_end": 4 + 9 * i},
    )


def table_row(i: int) -> _SearchHit:
    return _hit(
        i,
        f"table://acme/deploys/{i:06d}",
        f"deploys row {i}",
        synced_from=SyncedFrom(name="deploys", kind="table", document_id=f"{i:06d}"),
        locator={"sheet": "deploys", "row_start": 2 + i, "row_end": 2 + i},
        block_type="row",
    )


CLASSES: dict[str, Callable[[int], _SearchHit]] = {
    "page": page,
    "chat thread": chat_thread,
    "transcript": transcript,
    "ticket": ticket,
    "repository file": repository_file,
    "table row": table_row,
}


def _hits(make: Callable[[int], _SearchHit]) -> list[dict[str, Any]]:
    return [make(i).model_dump(mode="json") for i in range(VARIANTS)]


def _by_search(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hits as `loom_search` serves them over MCP."""
    payload = {"memory": {"results": []}, "knowledge": {"results": hits}}
    return list(lean_search_result(payload, {"query": "q"}, HOME)["knowledge"]["results"])


def _by_name(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hits as `knowledge.search` called by name serves them over MCP."""
    answer = mcp_op_result("knowledge.search", {"results": hits}, {"query": "q"}, None)
    return list(answer["results"])


def metadata_chars(hit: dict[str, Any]) -> int:
    """The characters of `hit`'s metadata, as compact JSON."""
    kept = {k: v for k, v in hit.items() if k not in NOT_METADATA}
    return len(json.dumps(kept, separators=(",", ":"), ensure_ascii=False))


def p95(sizes: list[int]) -> int:
    """The 95th percentile of `sizes`, by nearest rank."""
    return sorted(sizes)[math.ceil(0.95 * len(sizes)) - 1]


@pytest.mark.parametrize("serve", [_by_search, _by_name], ids=["loom_search", "by_name"])
@pytest.mark.parametrize("kind", list(CLASSES))
def test_each_content_class_stays_within_the_metadata_budget(
    kind: str, serve: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]
) -> None:
    served = serve(_hits(CLASSES[kind]))
    assert len(served) == VARIANTS
    sizes = [metadata_chars(hit) for hit in served]
    assert p95(sizes) <= BUDGET, (kind, sorted(sizes))


def test_a_kept_next_counts_toward_the_budget() -> None:
    """A hit of a search about another time keeps its `next`, which the count includes;
    a hit whose `next` is the default read leaves it out."""
    past, today = _hits(page)[:2]
    past["next"]["arguments"]["known_as_of"] = AT.isoformat()
    kept, left = _by_name([past, today])
    assert kept["next"]["arguments"]["known_as_of"] == AT.isoformat() and "next" not in left
    without = {k: v for k, v in kept.items() if k != "next"}
    assert metadata_chars(kept) > metadata_chars(without)


def test_a_field_added_later_counts_toward_the_budget() -> None:
    hit = _by_name(_hits(page))[0]
    assert metadata_chars({**hit, "alternates": ["pages://space/ops/0001"]}) > metadata_chars(hit)


@pytest.mark.parametrize("kind", ["page", "chat thread", "ticket"])
def test_the_lean_rules_keep_the_class_within_the_budget(kind: str) -> None:
    """The same hits as HTTP serves them, every default value and per-passage author
    included, are over the budget: the default values and the authors' links are what
    the lean result leaves out."""
    assert p95([metadata_chars(hit) for hit in _hits(CLASSES[kind])]) > BUDGET


def _decision(i: int, kind: str) -> dict[str, Any]:
    """A `loom_search` memory hit of a decision mined from a meeting or a chat thread, as
    HTTP serves it, its quote included: a decision with no word to check, its document in
    another namespace than the caller's home on every fifth variant, confirmed by a person
    on every sixth, its meeting recorded in two files on every third."""
    meeting = kind == "meeting"
    namespace = "team-calls" if i % 5 == 0 else HOME
    said_at = AT + timedelta(minutes=i)
    if meeting:
        uri = f"recording://meetings/2026-11-{1 + i % 28:02d}/{i:04d}"
        title, section = f"Weekly {_title(i, 'sync:')}", _title(i, f"12:{34 + i}:")
        files = 2 if i % 3 == 0 else 1
        ms = 754_000 + 1000 * i
        place: dict[str, Any] = {
            "offset_start_ms": ms,
            "recording_file": files,
            "offset_text": quote_offset_text(ms, "turn", file=files, files=files),
            "link": f"https://meet.example.com/rec/{i:04d}",
            "link_kind": "recording",
        }
    else:
        uri = f"slack://T0EXAMPLE/C0{i:02d}EXAMPLE/1796306640.{i:06d}"
        title, section = f"#ops · thread started 14:{i:02d} UTC · 3 Nov 2026", ""
        place = {"link": _chat_link(i)(i), "link_kind": "chat"}
    confirmation = Confirmation()
    if i % 6 == 0:
        confirmed = ConfirmedBy(actor="human:ana@example.com", at=AT, participant=True)
        confirmation = Confirmation(state="confirmed", by=[confirmed])
    hit = _MemorySearchHit(
        memory_key=f"decision:{i:016x}",
        memory_type="decision",
        content_excerpt=" ".join(WORDS),
        distance=0.33,
        similarity=0.67,
        rank_score=0.6703358292579651 - i / 997,
        version=1797790623583263419 + i,
        valid_at=f"{said_at:%Y-%m-%d %H:%M:%S}",
        source="fact",
        namespace="" if namespace == HOME else namespace,
        source_resource_id=citation_prefix(namespace, uri) + section,
        origin="meeting" if meeting else "chat",
        confirmation=confirmation,
        check_flags=[],
    )
    hit._row_identity = (EXTRACTOR_AGENT, "-", "-")
    quote = DecisionQuoteHit(
        source_title=title,
        speaker=PEOPLE[i % len(PEOPLE)],
        said_at=said_at,
        next=NextCall(op="knowledge.get", arguments={"source_uri": uri, "namespace": namespace}),
        **place,
    )
    return {**hit.model_dump(mode="json"), "quote": quote.model_dump(mode="json")}


@pytest.mark.parametrize("kind", ["meeting", "chat thread"])
def test_a_decision_hit_with_its_quote_stays_within_the_metadata_budget(kind: str) -> None:
    """Fails when a mined decision's hit, its quote included, is over the budget at the
    95th percentile as `loom_search` serves it over MCP, or when its quote carries the
    quoted words or loses the title, the speaker, the time, the link or the read of the
    quoted document. The same hits as HTTP serves them are over it: the lean rules are
    what keeps them within."""
    hits = [_decision(i, kind) for i in range(VARIANTS)]
    payload = {"memory": {"results": hits}}
    served = lean_search_result(payload, {"query": "q"}, HOME)["memory"]["results"]
    assert len(served) == VARIANTS
    for hit in served:
        quote = hit["quote"]
        assert {"source_title", "speaker", "said_at", "link", "next"} <= quote.keys(), quote
        assert "text" not in quote
    sizes = [metadata_chars(hit) for hit in served]
    assert p95(sizes) <= BUDGET, (kind, sorted(sizes))
    assert p95([metadata_chars(hit) for hit in hits]) > BUDGET
