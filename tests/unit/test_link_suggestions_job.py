"""One suggestion job (`link_suggestions.run_job`): its new rows read by id under the stored
read scope, with neither `high` nor session-scoped rows and one audience; the stored kind
rows nearest each, on the capture's line and readable by every reader of every new row,
the workstream's first; one model call, asked once more at twice the cap when cut, with the
complete items of a reply cut twice kept; and the filters a suggestion must pass before it
is stored pending."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.identity.domain.read_scope import ReadFilters, row_in_read_scope
from server.llm.client import LLMResult
from server.memory.app import decision_supersede, key_supersession, link_suggestions
from server.memory.domain import link_suggestions as domain
from server.memory.domain.search_types import SearchHit, SearchQuery
from server.memory.store import link_suggestions as store
from server.memory.store import operator_edges, reads, refusals
from server.memory.store.link_suggestions import Job
from server.memory.store.rows import MemoryRow
from server.settings import settings

ORG, NS = "acme", "team"
AT = datetime(2026, 12, 1, 9, 0, 0)
WHOLE = {"scope": "namespace", "user_id": None, "session_id": None}
CUT = json.loads(
    (Path(__file__).parent / "fixtures" / "link_suggestions" / "cut_reply.json").read_text()
)
LINE = ["repo:loom", "branch:main", "lineage:sess-1", "work:export"]


def row(mid: str, key: str, value: str, **over: Any) -> MemoryRow:
    fields: dict[str, Any] = {
        "memory_id": mid,
        "org": ORG,
        "namespace": NS,
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "sess-1",
        "memory_key": key,
        "memory_type": "semantic",
        "value": value,
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": AT,
        "expires_at": None,
        "content_sha256": f"sha-{mid}",
        "tags": ["source:claude-code", "source_role:user"],
    }
    return MemoryRow(**(fields | over))


N1 = row("m1", "export_reads_ledger", "The export reads every row id from the ledger first.")
N2 = row("m2", "export_deadline", "The export must finish within one hour of the close.")
S1 = row(
    "s1",
    "hyp:ledger-complete",
    "The ledger holds every row id the export needs.",
    memory_type="hypothesis",
    tags=["repo:loom"],
)
S2 = row(
    "s2",
    "req:hourly-export",
    "Exports finish within an hour.",
    memory_type="requirement",
    tags=["repo:loom"],
)
LINK = {
    "from": "N1",
    "to": "S1",
    "quote": "reads every row id from the ledger",
    "reason": "The export works only if the ledger holds every row id it reads.",
    "relation": "supports",
}
KIND = {"row": "N2", "kind": "requirement", "status": "", "reason": "States a deadline."}


@dataclass
class _Replies:
    """A model that answers each call with the next (text, stop_reason)."""

    replies: list[tuple[str, str]]
    model: str = "gpt-6.1-sol"
    provider: str = "openai"
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResult:
        self.calls.append(
            {"system": system, "user": user, "max_tokens": max_tokens, "format": response_format}
        )
        text, stop = self.replies[len(self.calls) - 1]
        return LLMResult(
            text=text,
            tokens_in=100,
            tokens_out=50,
            provider=self.provider,
            model=self.model,
            stop_reason=stop,
        )


def reply(*, kinds: Sequence[dict[str, Any]] = (), links: Sequence[dict[str, Any]] = ()) -> str:
    return json.dumps({"kinds": list(kinds), "links": list(links)})


@dataclass
class World:
    rows: list[MemoryRow] = field(default_factory=list)
    # The keys each search answers, by the new row's text (or "work:" for the mean search).
    near: dict[str, list[tuple[str, float]]] = field(default_factory=dict)
    pending_kinds: list[tuple[str, str, str]] = field(default_factory=list)
    rejected: set[str] = field(default_factory=set)
    stored: dict[str, dict[str, Any]] = field(default_factory=dict)
    live: list[dict[str, Any]] = field(default_factory=list)
    blacklisted: str = ""
    forgotten: str = ""
    written: list[dict[str, Any]] = field(default_factory=list)
    drops: list[tuple[str, int]] = field(default_factory=list)
    searches: list[SearchQuery] = field(default_factory=list)
    embeds: list[list[str]] = field(default_factory=list)
    # Whether each read of rows by id was made in sequence.
    strong_reads: list[bool] = field(default_factory=list)
    # The keys of each read of every live row at some decision keys.
    key_reads: list[list[str]] = field(default_factory=list)
    llm: _Replies = field(default_factory=lambda: _Replies([]))


class _Embedder:
    model_name = "fake-embedder"

    def __init__(self, world: World) -> None:
        self.world = world

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.world.embeds.append(list(texts))
        return [[1.0, float(i)] for i in range(len(texts))]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(rows=[N1, N2, S1, S2])
    texts: list[str] = []

    async def heads_by_ids(
        org: str, ns: str, ids: list[str], *, strong: bool = False, **_: Any
    ) -> dict[str, MemoryRow]:
        w.strong_reads.append(strong)
        return {r.memory_id: r for r in w.rows if r.memory_id in ids}

    async def get_many_by_keys(identity: Any, keys: list[str], *, scope: ReadFilters, **_: Any):
        return [
            r
            for r in w.rows
            if r.memory_key in keys
            and row_in_read_scope(scope, r.user_id, r.session_id)
            and r.sensitivity != "high"
        ]

    async def live_rows(org: str, ns: str, keys: list[str], *, scope: ReadFilters, **_: Any):
        w.key_reads.append(list(keys))
        return [
            {"memory_id": r.memory_id, "memory_key": r.memory_key, "memory_type": r.memory_type}
            for r in w.rows
            if r.memory_key in keys
            and r.status in ("active", "duplicate", "conflicted")
            and row_in_read_scope(scope, r.user_id, r.session_id)
        ]

    async def embed_many(texts_in: list[str]) -> list[list[float]]:
        texts[:] = texts_in
        w.embeds.append(list(texts_in))
        return [[1.0, float(i)] for i in range(len(texts_in))]

    embedder = _Embedder(w)
    embedder.embed_many = embed_many  # type: ignore[method-assign]

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        w.searches.append(q)
        if q.tags:
            near = w.near.get("work:", [])
        else:
            near = w.near.get(texts[int(q.query_vec[1])], [])
        return [
            SearchHit(memory_key=k, memory_type="", content_excerpt="", distance=d) for k, d in near
        ]

    async def pending_kind_rows(org: str, ns: str, *, exclude_keys: Any, now: Any, **_: Any):
        return [p for p in w.pending_kinds if p[0] not in exclude_keys]

    async def rejected(org: str, ns: str, fps: Sequence[str], **_: Any) -> set[str]:
        return {fp for fp in fps if fp in w.rejected}

    async def by_fingerprints(org: str, ns: str, fps: Sequence[str], **_: Any):
        return {fp: w.stored[fp] for fp in fps if fp in w.stored}

    async def put_suggestions(rows: list[dict[str, Any]], **_: Any) -> None:
        w.written.extend(rows)

    async def live_between(org: str, ns: str, triples: Any, **_: Any) -> list[dict[str, Any]]:
        return [e for e in w.live if (e["from_key"], e["to_key"], e["relation"]) in set(triples)]

    async def find_match(*, org: str, namespace: str, value: str, **_: Any) -> Any:
        return object() if w.blacklisted and w.blacklisted in value else None

    async def without_forgotten(ch: Any, items: list[Any], policy: list[Any]):
        gone = [i for i in items if w.forgotten and w.forgotten in i.reason]
        return [i for i in items if i not in gone], gone

    async def effective(org: str, ns: str) -> str:
        return ""

    from server.memory.app import retrieval

    monkeypatch.setattr(reads, "heads_by_ids", heads_by_ids)
    monkeypatch.setattr(reads, "get_many_by_keys", get_many_by_keys)
    monkeypatch.setattr(key_supersession, "live_rows", live_rows)
    monkeypatch.setattr(decision_supersede, "get_client", lambda: None)
    monkeypatch.setattr(link_suggestions, "get_embedder", lambda: embedder)
    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    monkeypatch.setattr(store, "pending_kind_rows", pending_kind_rows)
    monkeypatch.setattr(store, "rejected", rejected)
    monkeypatch.setattr(store, "by_fingerprints", by_fingerprints)
    monkeypatch.setattr(store, "put_suggestions", put_suggestions)
    monkeypatch.setattr(operator_edges, "live_between", live_between)
    monkeypatch.setattr(link_suggestions.blacklist_guard, "find_match", find_match)
    monkeypatch.setattr(refusals, "without_forgotten", without_forgotten)
    monkeypatch.setattr(link_suggestions.extraction_policy, "effective", effective)
    monkeypatch.setattr(link_suggestions, "get_client", lambda: None)
    monkeypatch.setattr(link_suggestions, "_client", lambda: w.llm)
    monkeypatch.setattr(
        link_suggestions,
        "record_drop",
        lambda org, ns, stage, reason, n=1, **_: w.drops.append((reason, n)),
    )
    return w


def job(*ids: str, read_scope: Any = WHOLE, line_tags: Sequence[str] = LINE, **over: Any) -> Job:
    built = store.job_row(
        org=ORG,
        namespace=NS,
        agent="claude-code",
        user_id="-",
        session_id="sess-1",
        run_id="-",
        capture_id="cap-1",
        memory_ids=list(ids),
        line_tags=list(line_tags),
        owner="human:ana",
        enqueued_by="human:ana",
        capture_origin="claude-code",
        read_scope=json.dumps(read_scope) if not isinstance(read_scope, str) else read_scope,
        now=AT,
    )
    return Job.from_row(built | over)


def run(j: Job) -> link_suggestions.JobOutcome:
    return asyncio.run(link_suggestions.run_job(j))


def prompt(w: World) -> str:
    return w.llm.calls[0]["user"]


def test_new_rows_drop_high_and_session_scoped(world: World) -> None:
    """Fails when a `high` row, one whose text reads high, or a session-scoped row reaches
    the prompt."""
    world.rows += [
        row("m3", "card", "Card 4111 1111 1111 1111 pays the vendor.", sensitivity="high"),
        row("m4", "scoped", "This session only: use the staging bucket.", tags=["scope:session"]),
    ]
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.llm.replies = [(reply(), "")]
    run(job("m1", "m3", "m4"))
    assert "4111" not in prompt(world) and "staging bucket" not in prompt(world)
    assert "[N2]" not in prompt(world)


def test_job_of_only_high_rows_skips_with_no_call(world: World) -> None:
    world.rows = [row("m3", "card", "secret", sensitivity="high")]
    assert run(job("m3")) == link_suggestions.JobOutcome("skipped", "no_rows")
    assert world.llm.calls == []


def test_a_decision_row_carries_its_stage() -> None:
    """Fails when the validator cannot tell a decided decision from an undecided one: only
    a decided one may replace another."""
    decided = row(
        "d1",
        "decision:1111111111111111",
        "Build the export from the ledger.",
        memory_type="decision",
        tags=["decision", "source:claude-code", "source_role:user"],
    )
    # A coding capture's rule the assistant alone said, which no person attests.
    floated = decided.model_copy(
        update={"tags": ["decision", "source:claude-code", "source_role:assistant"]}
    )
    assert [
        link_suggestions._prompt_row("N1", r, domain.NEW_ROW_CHARS).stage
        for r in (decided, floated, N1)
    ] == ["decided", "undecided", ""]


def test_new_rows_read_by_id(world: World) -> None:
    """Fails when another identity's newer row at the same key answers for the job's row,
    or when the rows are read other than in sequence: the job is due as soon as the
    capture wrote them, and a replica that lacks them would end it `no_rows`."""
    world.rows.append(row("m9", N1.memory_key, "Bo's newer text at the same key.", user_id="bo"))
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.llm.replies = [(reply(), "")]
    run(job("m1"))
    assert N1.value in prompt(world) and "Bo's newer text" not in prompt(world)
    assert world.strong_reads == [True]


def test_new_rows_of_two_audiences_keep_the_first(world: World) -> None:
    """Fails when a new row another set of readers reads joins the first one's prompt, or
    is not counted as `audience`."""
    world.rows.append(row("m5", "bo_note", "Bo's own note on the export.", user_id="bo"))
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.llm.replies = [(reply(), "")]
    run(job("m1", "m5"))
    assert "Bo's own note" not in prompt(world)
    assert ("audience", 1) in world.drops


def test_candidates_reach_every_new_row(world: World) -> None:
    """Fails when a candidate some reader of a new row cannot read reaches the prompt: for a
    row of one user's session, a team row, another user's and another session's are left
    out; for a team row, every one stays."""
    ana = row("m6", "ana_fact", "Ana's export reads the ledger.", user_id="ana")
    cands = [
        row("c1", "dec:team", "Team decision on exports.", memory_type="decision", user_id="-"),
        row("c2", "dec:bo", "Bo's decision on exports.", memory_type="decision", user_id="bo"),
        row(
            "c3",
            "dec:ana-other",
            "Ana's other-session decision.",
            memory_type="decision",
            user_id="ana",
            session_id="sess-2",
        ),
        row("c4", "dec:ana", "Ana's decision on exports.", memory_type="decision", user_id="ana"),
    ]
    world.rows += [ana, *cands]
    near = [(c.memory_key, 0.1) for c in cands]
    world.near = {ana.value: near, N1.value: near}
    world.llm.replies = [(reply(), ""), (reply(), "")]
    run(job("m6"))
    user_prompt = prompt(world)
    assert "Ana's decision" in user_prompt
    assert not any(t in user_prompt for t in ("Team decision", "Bo's decision", "other-session"))
    world.llm.calls.clear()
    world.llm.replies = [(reply(), "")]
    run(job("m1"))
    assert all(c.value in prompt(world) for c in cands)


def test_candidates_tiers_workstream_then_repo(world: World) -> None:
    """Fails when the workstream's rows do not come first, then the repository's, whatever
    their distance."""
    ws = row("c5", "dec:ws", "Workstream decision.", memory_type="decision", tags=["work:export"])
    other = row("c6", "dec:other", "Far decision.", memory_type="decision", tags=[])
    world.rows += [ws, other]
    world.near = {N1.value: [(other.memory_key, 0.01), (S1.memory_key, 0.3), (ws.memory_key, 0.5)]}
    world.llm.replies = [(reply(), "")]
    run(job("m1"))
    text = prompt(world)
    assert text.index("Workstream decision") < text.index(S1.value) < text.index("Far decision")


def test_candidates_exclude_new_rows_and_other_lines(world: World) -> None:
    """Fails when a new row is shown again as a stored row, or another branch's scoped row
    reaches the prompt."""
    branch = row(
        "c7",
        "dec:feature",
        "Feature-branch decision.",
        memory_type="decision",
        tags=["scope:branch", "repo:loom", "branch:feature-x"],
    )
    world.rows += [branch, row("m7", "dec:new", "A new decision.", memory_type="decision")]
    world.near = {
        N1.value: [("dec:new", 0.1), (branch.memory_key, 0.1), (S1.memory_key, 0.2)],
    }
    world.llm.replies = [(reply(), "")]
    run(job("m1", "m7"))
    text = prompt(world)
    assert "Feature-branch decision" not in text
    assert text.count("A new decision.") == 1 and "[S2]" not in text


def test_pending_kind_rows_join_candidates(world: World) -> None:
    """Fails when a row with a pending kind suggestion is not a candidate, or the prompt
    does not say its kind is suggested."""
    plain = row("c8", "ledger_rule", "Every export reads the ledger.", tags=[])
    world.rows.append(plain)
    world.pending_kinds = [(plain.memory_key, "requirement", "")]
    world.llm.replies = [(reply(), "")]
    run(job("m1"))
    assert "(requirement; suggested, not accepted)" in prompt(world)
    assert plain.value in prompt(world)


def test_a_decision_whose_key_holds_another_is_not_suggested_replaced(world: World) -> None:
    """Fails when a new decision is suggested to replace a stored one whose key holds
    another live decision, one the prompt leaves out included: an accept retires only the
    decision its card shows and nothing at such a key, so the suggestion could never be
    accepted. Fails too when the keys are read beside no new decision."""
    tags = ["decision", "source:claude-code", "source_role:user"]
    new = row(
        "m8",
        "decision:7c1e0f9a2b4d6e83",
        "Export from the event stream. This replaces the nightly ledger dump and the weekly "
        "CSV export, which we no longer run.",
        memory_type="decision",
        user_id="ana",
        tags=tags,
    )
    dump = row(
        "d1",
        "decision:3f9a1c7e5b2d8046",
        "Export from a nightly dump of the ledger.",
        memory_type="decision",
        user_id="ana",
        tags=tags,
    )
    # The team's decision at the same key, which not every reader of ana's rows reads.
    team = dump.model_copy(update={"memory_id": "d2", "user_id": "-", "value": "Team dump."})
    csv = row(
        "d3",
        "decision:5d2b8e4f1a9c0736",
        "Send a weekly CSV export to finance.",
        memory_type="decision",
        user_id="ana",
        tags=tags,
    )
    world.rows += [new, dump, team, csv]
    world.near = {new.value: [(dump.memory_key, 0.1), (csv.memory_key, 0.2)]}
    replaces = {"reason": "The new decision says it is no longer run.", "relation": "supersedes"}
    links = [
        {"from": "N1", "to": "S1", "quote": "replaces the nightly ledger dump", **replaces},
        {"from": "N1", "to": "S2", "quote": "the weekly CSV export, which we no", **replaces},
    ]
    world.llm.replies = [(reply(links=links), ""), (reply(), "")]
    run(job("m8"))
    assert "Team dump." not in prompt(world)
    assert [(r["target_memory_id"], r["relation"]) for r in world.written] == [("d3", "supersedes")]
    assert ("shared_key", 1) in world.drops
    assert world.key_reads == [[dump.memory_key, csv.memory_key]]
    world.key_reads.clear()
    run(job("m1"))
    assert world.key_reads == []


def test_a_decision_under_a_plain_key_may_replace_but_is_never_replaced(world: World) -> None:
    """A memory adopted as a decision through a kind suggestion keeps its own key, where
    `decision.record(supersedes=...)`, and so an accept, retires nothing: a link saying a
    new decision replaces it is left out, while one saying it replaces a decision under a
    decision key is kept. Fails when the pass suggests a replacement no accept can take."""
    tags = ["decision", "source:claude-code", "source_role:user"]
    stream = "Export from the event stream. This replaces the nightly ledger dump."
    dump = "Export from a nightly dump of the ledger."
    adopted = row("d1", "export/nightly-dump", dump, memory_type="decision", tags=tags)
    new = row("m8", "decision:7c1e0f9a2b4d6e83", stream, memory_type="decision", tags=tags)
    recorded = row("d2", "decision:3f9a1c7e5b2d8046", dump, memory_type="decision", tags=tags)
    newer = row(
        "m9", "export/stream", f"{stream} Run it hourly.", memory_type="decision", tags=tags
    )
    world.rows += [adopted, new]
    world.near = {new.value: [(adopted.memory_key, 0.1)]}
    replaces = {
        "from": "N1",
        "to": "S1",
        "quote": "replaces the nightly ledger dump",
        "reason": "The new decision says the nightly dump is no longer run.",
        "relation": "supersedes",
    }
    world.llm.replies = [(reply(links=[replaces]), ""), (reply(links=[replaces]), "")]
    run(job("m8"))
    assert "[S1] (decision" in prompt(world)
    assert world.written == [] and ("not_decision_key", 1) in world.drops
    # Its key is never read for the other live decisions an accept would leave whole.
    assert world.key_reads == []
    world.rows = [newer, recorded]
    world.near = {newer.value: [(recorded.memory_key, 0.1)]}
    run(job("m9"))
    assert [(r["memory_id"], r["target_memory_id"], r["relation"]) for r in world.written] == [
        ("m9", "d2", "supersedes")
    ]


def test_one_search_per_new_row(world: World) -> None:
    """Fails when the new rows are embedded in more than one call, or a job runs more than
    one search a row plus the workstream's, or a search is not held to the kind types."""
    world.rows += [row(f"x{i}", f"k{i}", f"Row number {i} of the capture.") for i in range(20)]
    world.llm.replies = [(reply(), "")]
    run(job(*[f"x{i}" for i in range(20)]))
    assert len(world.embeds) == 1 and len(world.embeds[0]) == domain.NEW_ROWS
    assert len(world.searches) == domain.NEW_ROWS + 1
    assert all(
        set(q.memory_types) == {"requirement", "hypothesis", "experiment", "decision"}
        for q in world.searches
    )
    assert [q.tags for q in world.searches if q.tags] == [["work:export"]]


def test_two_unrelated_rows_each_find_their_decision(world: World) -> None:
    """Fails when one row's nearest stored row crowds out the other's."""
    d1 = row("d1", "dec:ledger", "Decision on the ledger.", memory_type="decision")
    d2 = row("d2", "dec:close", "Decision on the close.", memory_type="decision")
    world.rows += [d1, d2]
    world.near = {N1.value: [(d1.memory_key, 0.1)], N2.value: [(d2.memory_key, 0.1)]}
    world.llm.replies = [(reply(), "")]
    run(job("m1", "m2", line_tags=["repo:loom"]))
    assert d1.value in prompt(world) and d2.value in prompt(world)


def test_suggestions_stored_pending_with_their_ends(world: World) -> None:
    """Fails when a kept suggestion is not stored pending, bound to the rows it read."""
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.llm.replies = [(reply(kinds=[KIND], links=[LINK]), "")]
    out = run(job("m1", "m2"))
    assert (out.state, out.n, out.model) == ("done", 2, "gpt-6.1-sol")
    kind, link = world.written
    assert (kind["type"], kind["memory_id"], kind["suggested_kind"]) == (
        "kind",
        "m2",
        "requirement",
    )
    assert (link["memory_id"], link["target_memory_id"], link["target_sha256"]) == (
        "m1",
        "s1",
        "sha-s1",
    )
    assert all(r["state"] == "pending" and r["owners"] == ["human:ana"] for r in world.written)
    assert link["workstream"] == "export" and link["prompt_version"] == domain.PROMPT_VERSION
    assert world.llm.calls[0]["format"] == domain.RESPONSE_FORMAT


def test_parse_error_fails_at_once(world: World) -> None:
    """Fails when an uncut reply that is not JSON is retried or ends other than `parse`."""
    world.llm.replies = [("not json", "stop")]
    with pytest.raises(link_suggestions.JobFailed) as e:
        run(job("m1"))
    assert e.value.reason == "parse" and len(world.llm.calls) == 1


def test_cut_reply_retries_at_twice_the_cap(world: World) -> None:
    """Fails when a reply cut at its cap is not asked once more at twice the cap, or the
    second reply is not the one used."""
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.llm.replies = [(CUT["text"], "length"), (reply(links=[LINK]), "stop")]
    out = run(job("m1"))
    assert [c["max_tokens"] for c in world.llm.calls] == [
        domain.MAX_OUTPUT_TOKENS,
        2 * domain.MAX_OUTPUT_TOKENS,
    ]
    assert (out.n, out.reason, out.tokens_in, out.tokens_out) == (1, "", 200, 100)


def test_twice_cut_reply_salvages_complete_items(world: World) -> None:
    """Fails when a reply cut twice loses its complete items, or the job does not say it
    salvaged them."""
    world.near = {N1.value: [(S1.memory_key, 0.2)], N2.value: [(S2.memory_key, 0.2)]}
    world.llm.replies = [(CUT["text"], CUT["stop_reason"])] * 2
    out = run(job("m1", "m2"))
    assert (out.state, out.reason, out.n) == ("done", "salvaged", 1)
    assert world.written[0]["to_key"] == S1.memory_key


def test_cut_reply_with_no_complete_item_fails(world: World) -> None:
    cut = '{"kinds": [], "links": [{"from": "N1", "to": "S1", "quote": "reads ev'
    world.llm.replies = [(cut, "max_tokens")] * 2
    with pytest.raises(link_suggestions.JobFailed) as e:
        run(job("m1"))
    assert e.value.reason == "parse"


def test_cut_reply_without_a_stop_reason_is_read_by_its_text(world: World) -> None:
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.llm.replies = [(CUT["text"], ""), (reply(links=[LINK]), "")]
    run(job("m1"))
    assert len(world.llm.calls) == 2


@pytest.mark.parametrize(
    "stored", ["", "{bad", json.dumps({"scope": "refused"}), json.dumps({"scope": "own_user"})]
)
def test_refused_scope_fails(world: World, stored: str) -> None:
    """Fails when a job whose stored read scope does not replay reads anything: none
    stored, unreadable, refused or incomplete."""
    with pytest.raises(link_suggestions.JobFailed) as e:
        run(job("m1", read_scope=stored))
    assert e.value.reason == "scope" and world.llm.calls == [] and world.searches == []


def test_narrowed_scope_reads_only_its_rows(world: World) -> None:
    """Fails when a writer narrowed to one user gets a new row or a candidate outside it."""
    ana = row("m6", "ana_fact", "Ana's export reads the ledger.", user_id="ana")
    world.rows.append(ana)
    world.near = {ana.value: [(S1.memory_key, 0.2)]}
    world.llm.replies = [(reply(), "")]
    out = run(
        job("m6", "m1", read_scope={"scope": "own_user", "user_id": "ana", "session_id": None})
    )
    assert N1.value not in prompt(world) and S1.value not in prompt(world)
    assert out.state == "done"
    assert all(q.user_id == "ana" for q in world.searches)


def _fp_link() -> str:
    return domain.fingerprint_link(ORG, NS, N1.memory_key, "supports", S1.memory_key)


def test_rejected_fingerprint_filtered(world: World) -> None:
    """Fails when a pair a person rejected is stored again, though no row of it is left in
    the suggestions table."""
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.rejected = {_fp_link()}
    world.llm.replies = [(reply(links=[LINK]), "")]
    out = run(job("m1"))
    assert world.written == [] and out.n == 0
    assert ("rejected_before", 1) in world.drops


def test_accepted_fingerprint_filtered(world: World) -> None:
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.stored = {_fp_link(): {"state": "accepted"}}
    world.llm.replies = [(reply(links=[LINK]), "")]
    run(job("m1"))
    assert world.written == [] and ("accepted_before", 1) in world.drops


def test_existing_edge_filtered(world: World) -> None:
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.live = [{"from_key": N1.memory_key, "to_key": S1.memory_key, "relation": "supports"}]
    world.llm.replies = [(reply(links=[LINK]), "")]
    run(job("m1"))
    assert world.written == [] and ("edge_exists", 1) in world.drops


def test_blacklisted_reason_filtered(world: World) -> None:
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.blacklisted = "holds every row id"
    world.llm.replies = [(reply(links=[LINK]), "")]
    run(job("m1"))
    assert world.written == [] and ("blacklisted", 1) in world.drops


def test_forgotten_reason_filtered(world: World) -> None:
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.forgotten = "holds every row id"
    world.llm.replies = [(reply(links=[LINK]), "")]
    run(job("m1"))
    assert world.written == [] and ("forgotten", 1) in world.drops


def test_pending_refresh_keeps_first_seen_and_adds_owner(world: World) -> None:
    """Fails when a refresh of a pending suggestion moves its partition key, drops an
    earlier owner, or brings its removal forward."""
    first = AT - timedelta(days=3)
    keep = AT + timedelta(days=60)
    world.near = {N1.value: [(S1.memory_key, 0.2)]}
    world.stored = {
        _fp_link(): {
            "state": "pending",
            "first_seen_at": first,
            "owners": ["human:bo"],
            "retain_until": keep,
        }
    }
    world.llm.replies = [(reply(links=[LINK]), "")]
    run(job("m1"))
    [r] = world.written
    assert r["first_seen_at"] == first and r["owners"] == ["human:bo", "human:ana"]
    assert r["retain_until"] >= keep


def test_nothing_to_suggest_makes_no_call(world: World) -> None:
    """Fails when a lone new row that has its kind, with no stored row near it, costs a
    call."""
    world.rows = [row("m8", "dec:alone", "A decision with nothing near.", memory_type="decision")]
    out = run(job("m8"))
    assert out == link_suggestions.JobOutcome("done", "nothing_to_suggest")
    assert world.llm.calls == []


def test_two_new_rows_with_kinds_and_no_candidates_still_ask(world: World) -> None:
    """Fails when two new rows that could link to each other are never asked about."""
    world.rows = [
        row(
            "e1",
            "exp:replay",
            "Replayed the export twice and lost no rows.",
            memory_type="experiment",
        ),
        row("h1", "hyp:loses-rows", "The export loses rows on replay.", memory_type="hypothesis"),
    ]
    world.llm.replies = [(reply(), "")]
    run(job("e1", "h1"))
    assert len(world.llm.calls) == 1


def test_pass_ignores_the_deployment_effort_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the suggestion client sends the deployment's effort pin rather than the
    effort the recorded cases were measured at, raised to the model's floor."""
    import server.llm.client as llm_client
    from server.llm import openai as oa
    from server.llm import traits

    sent: list[dict[str, Any]] = []

    class _Resp:
        status_code = 200
        text = "ok"

        def json(self) -> dict[str, Any]:
            return {
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }

    class _Http:
        async def post(self, url: str, headers: Any = None, json: Any = None, **_: Any) -> _Resp:
            sent.append(dict(json))
            return _Resp()

    monkeypatch.setattr(llm_client, "provider_key_missing", lambda p: False)
    monkeypatch.setattr(oa, "provider_key", lambda p: "k")
    monkeypatch.setattr(oa, "_http_client", lambda: _Http())
    monkeypatch.setattr(oa, "_raise_for_status", lambda r, _label: None)
    monkeypatch.setattr(settings, "llm_openai_reasoning_effort", "high")
    monkeypatch.setattr(settings, "memory_link_suggestions_model", "gpt-6.1-sol")
    traits.reset_for_tests()
    llm_client.reset()
    try:
        client = link_suggestions._client()
        assert link_suggestions.model_missing() is None
        traits.traits("gpt-6.1-sol").effort = "low"
        asyncio.run(client.complete("s", "u", max_tokens=100))
    finally:
        llm_client.reset()
        traits.reset_for_tests()
    assert sent[0]["reasoning"]["effort"] == "low"
