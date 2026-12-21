"""context.pack: decision-typed hits render as their own tagged section, and
`only_sections` restricts the pack to what a per-prompt caller asked for.

One memory.search feeds two planes on the wire: facts stay in
<memories>, decisions leave it and carry their structured record."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_search import MemorySearchOutput
from server.memory.app.context_pack import handle_context_pack
from server.memory.domain import code_change, served_label
from tests.unit.checked_pack_fakes import install_pack_target

_FACT = NS(
    namespace="ns",
    # the row's tags, as every search leg stamps them: none, so it applies everywhere
    _row_tags=(),
    memory_key="m1",
    content_excerpt="deploys are Tue/Thu",
    source="fact",
    source_resource_id="",
    rank_score=0.9,
    temporal_anchor="",
    valid_at="",
    memory_type="fact",
)
_DECISION = NS(
    namespace="ns",
    _row_tags=(),
    memory_key="d1",
    content_excerpt="we chose clickhouse",
    source="fact",
    source_resource_id="",
    rank_score=0.8,
    temporal_anchor="",
    valid_at="",
    memory_type="decision",
)
# what a block says once when a line it renders holds a link
_INDEXED = code_change.compared(["changed"])


def _search_stub(hits: list[Any], *, abstain: bool = False, confidence: float = 0.9) -> Any:
    async def _h(*a: Any, **k: Any) -> Any:
        return MemorySearchOutput.model_construct(
            results=hits,
            abstain=abstain,
            abstain_reason="low_confidence" if abstain else "",
            retrieval_confidence=confidence,
            retrieval_risk="abstain" if abstain else "low",
            route_agreement=1.0,
        )

    return _h


def _dead_other_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _empty(*a: Any, **k: Any) -> Any:
        return NS(
            rendered="",
            blocks=[],
            block_count=0,
            labels=[],
            section_count=0,
            entries=[],
            tokens_used=0,
            tokens_budget=0,
            truncated=False,
            matches=[],
        )

    for target in (
        "server.memory.app.working_memory.handle_working_memory_render",
        "server.memory.app.stack.handle_memory_stack",
        "server.memory.app.profile.handle_profile_render",
        "server.memory.app.procedure.handle_procedure_match",
    ):
        install_pack_target(monkeypatch, target, _empty)


def test_decision_hits_render_as_their_own_section(monkeypatch: pytest.MonkeyPatch) -> None:
    _dead_other_sections(monkeypatch)
    monkeypatch.setattr(
        # d1 recorded in two sessions: one line
        "server.memory.app.search.handle_memory_search",
        _search_stub([_FACT, _DECISION, NS(**{**vars(_DECISION), "rank_score": 0.7})]),
    )

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        assert keys == ["d1"]
        return {
            "d1": {
                "scenario": "pick a store for agent memory",
                "outcome": "ClickHouse",
                "reasoning": "one engine for vectors, text and time",
                "realized_outcome": "p95 under budget",
                "success": True,
                "made_at": "2026-09-01T10:00:00",
                "stage": "decided",
            }
        }

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)

    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="which store")
        )
    )

    assert "decisions" in out.sections and "memories" in out.sections
    dec = out.sections["decisions"]
    assert "[ns/d1 by=unknown] 2026-09-01 pick a store for agent memory" in dec
    assert "→ decided: ClickHouse" in dec
    assert "(because one engine for vectors, text and time)" in dec
    assert "realized: p95 under budget (succeeded)" in dec
    assert out.section_meta["decisions"]["citations"] == ["decision:ns/d1"]
    # The decision left the memories block; the fact stayed.
    assert "d1" not in out.sections["memories"]
    assert "deploys are Tue/Thu" in out.sections["memories"]
    assert "<decisions>" in out.rendered
    labels = {b.section: b.label for b in out.blocks}
    assert labels["decisions"] == "governance.decisions"


def test_record_fetch_failure_falls_back_to_the_excerpt(monkeypatch: pytest.MonkeyPatch) -> None:
    _dead_other_sections(monkeypatch)
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub([_DECISION]))

    async def _boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("records table missing")

    monkeypatch.setattr("server.memory.app.decision._decision_records", _boom)

    out = asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="q"))
    )
    assert out.sections["decisions"] == "- [ns/d1 by=unknown] we chose clickhouse"
    assert "memories" not in out.sections  # the only hit was a decision


@pytest.mark.parametrize(("abstain", "confidence"), [(True, 0.1), (False, 0.9)])
def test_a_decisions_section_carries_its_search_verdict(
    monkeypatch: pytest.MonkeyPatch, abstain: bool, confidence: float
) -> None:
    """When every hit is a decision the pack has no memories section, whose meta
    otherwise carries the search's verdict: the decisions meta carries it too, so a
    client that drops an abstaining answer drops these lines."""
    _dead_other_sections(monkeypatch)
    monkeypatch.setattr(
        "server.memory.app.search.handle_memory_search",
        _search_stub([_DECISION], abstain=abstain, confidence=confidence),
    )

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        return {}

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    out = asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="q"))
    )
    assert "memories" not in out.section_meta
    meta = out.section_meta["decisions"]
    verdict = (meta["abstain"], meta["retrieval_confidence"], meta["retrieval_risk"])
    assert verdict == (abstain, confidence, "abstain" if abstain else "low")


def test_a_decision_line_names_its_writer_also_when_the_reader_wrote_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a memory line leaves the reader's own `by=` out: the reader's own decision
    names them, beside their own fact that names no writer."""
    from server.memory.app.provenance import writer_actor
    from tests.unit.principals import acting_as, principal

    _dead_other_sections(monkeypatch)
    monkeypatch.setattr(
        "server.memory.app.search.handle_memory_search", _search_stub([_FACT, _DECISION])
    )
    me = principal("writer", namespaces=("ns",), subject="alice@example.com", service_account=False)
    with acting_as(me):
        mine = writer_actor()

        async def _actors(org: str, keys: Any, **kw: Any) -> Any:
            row = {"agent": "a", "user_id": "-", "session_id": "-", "actor": mine}
            return {("ns", key): [row] for key in ("m1", "d1")}

        monkeypatch.setattr("server.memory.store.actors_by_key", _actors)
        out = asyncio.run(
            handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="q"))
        )
    assert out.sections["decisions"] == "- [ns/d1 by=human:alice@example.com] we chose clickhouse"
    assert out.sections["memories"] == "- [memory:ns/m1] deploys are Tue/Thu"


def test_include_decisions_false_keeps_them_in_memories(monkeypatch: pytest.MonkeyPatch) -> None:
    _dead_other_sections(monkeypatch)
    monkeypatch.setattr(
        "server.memory.app.search.handle_memory_search", _search_stub([_FACT, _DECISION])
    )

    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", include_decisions=False)
        )
    )
    assert "decisions" not in out.sections
    assert "we chose clickhouse" in out.sections["memories"]


def test_only_sections_skips_every_other_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def _tracking(name: str) -> Any:
        async def _h(*a: Any, **k: Any) -> Any:
            calls.append(name)
            raise RuntimeError("should not have been called")

        return _h

    for target, name in (
        ("server.memory.app.working_memory.handle_working_memory_render", "working_memory"),
        ("server.memory.app.stack.handle_memory_stack", "memory_stack"),
        ("server.memory.app.profile.handle_profile_render", "profile"),
        ("server.knowledge.app.knowledge_search.handle_knowledge_search", "knowledge"),
        ("server.knowledge.app.session_search.search", "conversations"),
    ):
        install_pack_target(monkeypatch, target, _tracking(name))
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub([_FACT]))

    async def _match(*a: Any, **k: Any) -> Any:
        calls.append("procedures")
        return NS(matches=[])

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", _match)

    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(
                org="o",
                namespace="ns",
                agent="a",
                query="q",
                include_knowledge=True,
                include_conversations=True,
                only_sections=["memories", "decisions", "procedures"],
            )
        )
    )
    assert calls == ["procedures"]
    assert list(out.sections) == ["memories"]


def test_only_sections_rejects_unknown_names() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ContextPackInput(org="o", namespace="ns", agent="a", only_sections=["impact"])  # type: ignore[list-item]


def test_a_decision_whose_reasoning_is_its_outcome_gives_no_because(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dead_other_sections(monkeypatch)
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub([_DECISION]))
    ban = "Client-side retries only; no server retry setting."

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        rec = {"scenario": "where requests are retried", "outcome": ban, "reasoning": ban}
        return {"d1": {**rec, "stage": "decided"}}

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    out = asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="retries"))
    )
    dec = out.sections["decisions"]
    assert f"→ decided: {ban}" in dec and "because" not in dec


def test_a_proposed_decision_renders_as_undecided(monkeypatch: pytest.MonkeyPatch) -> None:
    _dead_other_sections(monkeypatch)
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub([_DECISION]))

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        # The record read says which decisions their writers recorded as proposed.
        return {"d1": {"scenario": "pick a store", "outcome": "Postgres", "stage": "proposed"}}

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    out = asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="store"))
    )
    dec = out.sections["decisions"]
    # The hit's tags were not read, so the line takes its record's stage.
    line = dec.splitlines()[-1]
    assert line == "- [ns/d1 by=unknown] (undecided) pick a store → Postgres"
    assert dec.splitlines()[0] == (
        "undecided: put forward, never decided; "
        "lines marked undecided are not rules: ask the user before acting on one."
    )


def test_a_line_whose_code_changed_says_so_with_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dead_other_sections(monkeypatch)
    changed = {"code_state": "changed", "code_changed_since": "c0ffee" * 4}
    fact = NS(**{**vars(_FACT), **changed})
    gone = {"code_state": "missing", "code_changed_since": "dead" * 10}
    decision = NS(**{**vars(_DECISION), **gone})
    moved = NS(**{**vars(_FACT), "memory_key": "m2", "code_state": "moved"})
    monkeypatch.setattr(
        "server.memory.app.search.handle_memory_search", _search_stub([fact, decision, moved])
    )

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        return {}

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    out = asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="q"))
    )
    memories = out.sections["memories"]
    assert memories.splitlines()[0] == _INDEXED
    assert "code_state=changed@c0ffeec0ffee] deploys are Tue/Thu" in memories
    assert "code_state=moved] deploys are Tue/Thu" in memories
    assert (
        "(the code it is about is gone, commit deaddeaddead: check before relying on it) "
        "we chose clickhouse"
    ) in out.sections["decisions"]


def test_a_line_whose_code_moved_names_where_it_is_now(monkeypatch: pytest.MonkeyPatch) -> None:
    """A memory line carries the place ahead of its text, beside its label; a decision
    line in its note."""
    _dead_other_sections(monkeypatch)
    link = {
        "code_namespace": "code-a",
        "path": "src/reader.py",
        "symbol": "reader::load_rows",
        "start_line": 12,
        "end_line": 40,
        "state": "moved",
        "was_path": "src/reader.py",
        "was_symbol": "reader::fetch_rows",
    }
    now = "`reader::fetch_rows` is now `reader::load_rows` at src/reader.py:12-40"
    moved = NS(**{**vars(_FACT), "code_state": "moved", "code_moved": [link]})
    edited = {"code_state": "changed", "code_changed_since": "c0ffee" * 4, "code_moved": [link]}
    changed = NS(**{**vars(_FACT), "memory_key": "m2", **edited})
    decision = NS(**{**vars(_DECISION), **edited})
    plain = NS(**{**vars(_FACT), "memory_key": "m3", "code_state": "moved"})
    monkeypatch.setattr(
        "server.memory.app.search.handle_memory_search",
        _search_stub([moved, changed, decision, plain]),
    )

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        return {}

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    out = asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="q"))
    )
    said, *lines = out.sections["memories"].splitlines()
    assert said == _INDEXED
    assert [ln.split("] ", 1)[1] for ln in lines] == [
        f"(code moved: {now}) deploys are Tue/Thu",
        f"(code moved: {now}) deploys are Tue/Thu",
        "deploys are Tue/Thu",
    ]
    assert [ln.split("] ", 1)[0].rsplit(" ", 1)[1] for ln in lines] == [
        "code_state=moved",
        "code_state=changed@c0ffeec0ffee",
        "code_state=moved",
    ]
    assert out.sections["decisions"].splitlines()[0] == _INDEXED
    assert (
        "(its code changed since it was written, commit c0ffeec0ffee: check before relying "
        f"on it; {now}) we chose clickhouse"
    ) in out.sections["decisions"]


def test_a_line_that_names_code_says_its_state_revision_and_write_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unlinked memory says so with the day it was written and the text it was written
    with; one whose code moved names the commit its link was anchored at; a fresh one
    says nothing of its link. The `date=` label stays the date the text is about."""
    _dead_other_sections(monkeypatch)
    cause = "the cause is in src/core/print_helpers.py:8"
    written = {"content_excerpt": cause, "created_at": "2026-03-02T10:00:00"}
    unlinked = NS(**{**vars(_FACT), **written, "code_state": "unlinked"})
    anchored = {"code_rev": "ba5e" * 10, "valid_at": "2025-01-15T00:00:00"}
    moved = NS(**{**vars(_FACT), **written, **anchored, "memory_key": "m2", "code_state": "moved"})
    fresh = NS(**{**vars(_FACT), **written, **anchored, "memory_key": "m4", "code_state": "fresh"})
    plain = NS(**{**vars(_FACT), "memory_key": "m3", "created_at": "2026-03-02T10:00:00"})

    def _memories(hits: list[Any]) -> list[str]:
        monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub(hits))
        pack = ContextPackInput(org="o", namespace="ns", agent="a", query="q")
        return asyncio.run(handle_context_pack(pack)).sections["memories"].splitlines()

    assert _memories([unlinked, moved, fresh, plain]) == [
        code_change.compared(["unlinked", "moved"]),
        f"- [memory:ns/m1 by=unknown code_state=unlinked written=2026-03-02] {cause}",
        "- [memory:ns/m2 by=unknown date=2025-01-15 code_state=moved"
        f" rev=ba5eba5eba5e written=2026-03-02] {cause}",
        f"- [memory:ns/m4 by=unknown date=2025-01-15] {cause}",
        "- [memory:ns/m3 by=unknown] deploys are Tue/Thu",
    ]
    assert _memories([moved, plain])[0] == _INDEXED
    # nothing is said of a link's state when no line shows one
    assert _memories([fresh, plain]) == [
        f"- [memory:ns/m4 by=unknown date=2025-01-15] {cause}",
        "- [memory:ns/m3 by=unknown] deploys are Tue/Thu",
    ]


def test_every_governed_definition_leads_the_memories_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four governed definitions from one namespace: the per-group cap never moves one
    below an ordinary fact."""
    _dead_other_sections(monkeypatch)
    governed = [
        NS(
            **{
                **vars(_FACT),
                "memory_key": f"definition/d{i}",
                "content_excerpt": f"term {i}",
                "rank_score": 5.0 - i,
                "memory_type": "definition",
                "governed": True,
            }
        )
        for i in range(4)
    ]
    # a row of another group, which the cap would otherwise put above the fourth
    other = NS(
        **{
            **vars(_FACT),
            "memory_key": "m2",
            "content_excerpt": "a resource row",
            "source_resource_id": "doc-1",
            "rank_score": 0.5,
        }
    )
    monkeypatch.setattr(
        "server.memory.app.search.handle_memory_search", _search_stub([*governed, _FACT, other])
    )
    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", top_k=6)
        )
    )
    block = out.sections["memories"]
    positions = [block.index(f"term {i}") for i in range(4)]
    assert positions == sorted(positions) and positions[-1] < block.index("a resource row")


@pytest.mark.parametrize(
    ("matches", "digest_available"), [(True, True), (False, True), (True, False)]
)
def test_guided_decision_uses_the_served_statement(
    monkeypatch: pytest.MonkeyPatch, matches: bool, digest_available: bool
) -> None:
    from server.core.hashing import served_content_sha256
    from server.memory.domain.decision_statement import memory_value
    from server.memory.domain.use_guidance import guidance_for_row

    _dead_other_sections(monkeypatch)
    record = {
        "scenario": "pick a store",
        "outcome": "use SQLite",
        "stage": "decided",
        "reasoning": "keep setup local",
        "realized_outcome": "the store opened",
    }
    selected = record if matches else {**record, "outcome": "use ClickHouse"}
    guidance = guidance_for_row({"status": "conflicted"})
    hit = NS(
        **{
            **vars(_DECISION),
            "content_excerpt": (
                selected["scenario"] if matches and digest_available else memory_value(selected)
            ),
            "_guidance_content_sha256": (
                served_content_sha256(memory_value(selected)) if digest_available else ""
            ),
            "use_guidance": guidance,
        }
    )
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub([hit]))

    async def records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        return {"d1": record}

    monkeypatch.setattr("server.memory.app.decision._decision_records", records)
    out = asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="store"))
    )

    assert selected["outcome"] in out.sections["decisions"]
    assert ("use SQLite" in out.sections["decisions"]) is matches
    assert ("decided:" in out.sections["decisions"]) is matches
    if matches:
        assert "because keep setup local" in out.sections["decisions"]
        assert "realized: the store opened" in out.sections["decisions"]
    (item,) = out.use_guidance
    assert item.citation == "decision:ns/d1"
    assert item.use_guidance == guidance


# --- undecided hits ------------------------------------------------------------

_IDEA = "Move CI caching to a Redis sidecar — floated by the assistant; the user said maybe later"
_LEGEND = served_label.legend(["(undecided, said=assistant)"], writer_shown=True)


def _undecided(base: Any, **over: Any) -> Any:
    return NS(**{**vars(base), "stage": "undecided", "said_by": "assistant", **over})


def test_undecided_hits_are_labelled_and_the_reply_explains_each_label_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dead_other_sections(monkeypatch)
    idea = _undecided(_DECISION, memory_key="ci_cache_redis_sidecar", content_excerpt=_IDEA)
    pref = _undecided(
        _FACT,
        memory_key="test_run_before_commit",
        memory_type="preference",
        content_excerpt="Run the unit suite with pytest -x -q before each commit",
        temporal_anchor="2026-12-09",
    )
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub([pref, idea]))

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        return {}

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    out = asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="ci"))
    )
    # every line here names its writer (no author was read), so the said part says whose
    assert out.sections["memories"].splitlines() == [
        _LEGEND,
        "- [memory:ns/test_run_before_commit by=unknown date=2026-12-09] "
        "(undecided, said=assistant) Run the unit suite with pytest -x -q before each commit",
    ]
    assert out.sections["decisions"].splitlines() == [
        _LEGEND,
        f"- [ns/ci_cache_redis_sidecar by=unknown] (undecided, said=assistant) {_IDEA}",
    ]
    # the raw reply prints each legend part once; each section keeps its own
    assert out.rendered.count(served_label.SAID_PART) == 1
    assert "<decisions>\n- [ns/ci_cache_redis_sidecar" in out.rendered


def test_startup_leaves_undecided_hits_out_and_asks_for_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.context_pack import OUT_OF_LINE_SLACK, STARTUP_SLACK

    _dead_other_sections(monkeypatch)
    idea = _undecided(_FACT, memory_key="idea", content_excerpt="an idea")
    rules = [NS(**{**vars(_FACT), "memory_key": f"r{i}", "stage": "decided"}) for i in range(3)]
    asked: list[int] = []

    async def _search(inp: Any, *a: Any, **k: Any) -> Any:
        asked.append(inp.top_k)
        return await _search_stub([idea, *rules])()

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", mode="startup", top_k=2)
        )
    )
    assert asked == [2 + OUT_OF_LINE_SLACK + STARTUP_SLACK]
    memories = out.sections["memories"]
    assert "an idea" not in memories and "undecided" not in memories
    assert [line.split("]")[0] for line in memories.splitlines()] == [
        "- [memory:ns/r0 by=unknown",
        "- [memory:ns/r1 by=unknown",
    ]


# ------------------------------------------------------------------ turn labels

_MINED = NS(
    **{
        **vars(_DECISION),
        "source_resource_id": "knowledge:ns/zoom://m#Weekly",
        "_row_identity": ("loom-decisions", "-", "-"),
        "_memory_id": "id-d1",
    }
)


# When the record was written, after the meeting: a line with the said day prints no other.
_RECORDED_AT = "2026-11-05T09:00:00"


def _mined_world(
    monkeypatch: pytest.MonkeyPatch, quote: Any, files: int, check_flags: tuple[Any, ...] = ()
) -> None:
    """d1, mined from a meeting whose outcome quote is `quote`, with the meeting's facts."""
    from datetime import UTC, datetime

    from server.knowledge.app.discussion_reads import ItemFacts
    from server.memory.app import decision_trust
    from server.memory.domain.lineage import LineageEdge

    _dead_other_sections(monkeypatch)
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub([_MINED]))

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        return {
            "d1": {
                "scenario": "pick a store",
                "outcome": "ClickHouse",
                "stage": "decided",
                "made_at": _RECORDED_AT,
            }
        }

    key = ("ns", "loom-decisions", "-", "-", "d1")
    edge = LineageEdge(
        org="o",
        key=key,
        doc_namespace="ns",
        source_uri="zoom://m",
        memory_id="id-d1",
        section="Weekly",
        doc_revision=2,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=(quote,),
        outcome_quote_sha256="",
        check_flags=check_flags,
        state="live",
        cause="",
        kept_by="",
        pass_id="p",
    )

    async def edges(org: str, keys: list[Any]) -> dict[Any, Any]:
        return {key: [edge]}

    async def facts(org: str, ns: str, uris: list[str]) -> dict[str, Any]:
        return {
            "zoom://m": ItemFacts(
                source_uri="zoom://m",
                revision=2,
                title="Weekly",
                topic="Weekly",
                item_time=datetime(2026, 11, 3, 14, tzinfo=UTC),
                source_name="zoom",
                source_link="",
                recording_link="https://zoom.us/rec/share/x",
                participant_emails=frozenset(),
                recording_files=files,
            )
        }

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", edges)
    monkeypatch.setattr(decision_trust.discussion_reads, "item_facts", facts)


def _quote(**over: Any) -> Any:
    from datetime import UTC, datetime

    from server.memory.domain.lineage import Quote

    base: dict[str, Any] = {
        "text": "we chose clickhouse",
        "turn_id": 4,
        "speaker": "Ben",
        "offset_start_ms": 754_000,
        "offset_end_ms": 760_000,
        "said_at": datetime(2026, 11, 3, 14, 12, tzinfo=UTC),
        "permalink": "",
        "recording_file": 1,
    }
    return Quote(**{**base, **over})


def _pack() -> Any:
    return asyncio.run(
        handle_context_pack(ContextPackInput(org="o", namespace="ns", agent="a", query="store"))
    )


def test_a_mined_meeting_decision_says_who_said_it_when_and_where(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mined_world(monkeypatch, _quote(), files=1)
    dec = _pack().sections["decisions"]
    assert (
        "- [ns/d1 by=unknown date=2026-11-03 speaker=Ben at=14:12Z offset=12:34 "
        "link=https://zoom.us/rec/share/x]" in dec
    )
    for part in (served_label.SPEAKER_PART, served_label.AT_PART, served_label.OFFSET_PART):
        assert part in dec
    # One date on the line: the said day, not the record's.
    assert _RECORDED_AT[:10] not in dec


def test_a_later_recording_file_is_named_in_the_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    later = _quote(
        offset_start_ms=5_000,
        said_at=datetime(2026, 11, 3, 14, 20, tzinfo=UTC),
        recording_file=2,
    )
    _mined_world(monkeypatch, later, files=2)
    dec = _pack().sections["decisions"]
    assert (
        "date=2026-11-03 speaker=Ben at=14:20Z offset=2/0:05 link=https://zoom.us/rec/share/x]"
        in dec
    )
    assert "N/m:ss" in served_label.OFFSET_PART and served_label.OFFSET_PART in dec


def test_each_turn_part_of_the_legend_prints_only_with_its_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A quote with a speaker and no said time or offset: speaker= alone.
    _mined_world(monkeypatch, _quote(said_at=None, offset_start_ms=None), files=1)
    dec = _pack().sections["decisions"]
    assert " by=unknown speaker=Ben link=" in dec
    # No said day in the bracket: the record's date follows it.
    assert f"link=https://zoom.us/rec/share/x] {_RECORDED_AT[:10]}" in dec
    assert served_label.SPEAKER_PART in dec
    assert served_label.AT_PART not in dec and served_label.OFFSET_PART not in dec


def test_a_recorded_decision_line_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _dead_other_sections(monkeypatch)
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search_stub([_DECISION]))

    async def _records(ch: Any, org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        # `made_at` is when the decision took effect (its valid_at), else when it was recorded.
        return {
            "d1": {
                "scenario": "pick a store",
                "outcome": "ClickHouse",
                "stage": "decided",
                "made_at": "2026-11-03T14:12:00",
            }
        }

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    dec = _pack().sections["decisions"]
    # A line with no said day in its bracket keeps the record's date after it.
    assert "- [ns/d1 by=unknown] 2026-11-03 " in dec
    assert "date=" not in dec
    assert "speaker=" not in dec and served_label.SPEAKER_PART not in dec


# ------------------------------------------------------------------ unconfirmed leads


def test_an_unconfirmed_meeting_decision_reads_as_a_lead(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a meeting decision no person confirmed reads as a decision to follow, or
    when its legend part prints after the turn parts or with a "; " or a quote in it."""
    from datetime import UTC, datetime

    later = _quote(
        speaker="Ana Ruiz",
        offset_start_ms=5_000,
        said_at=datetime(2026, 11, 3, 14, 20, tzinfo=UTC),
        recording_file=2,
    )
    _mined_world(monkeypatch, later, files=2)
    dec = _pack().sections["decisions"]
    assert dec.count("(unconfirmed meeting)") == 1
    assert "speaker=Ana%20Ruiz at=14:20Z offset=2/0:05 " in dec
    legend = dec.splitlines()[0]
    order = [
        legend.index(part)
        for part in (
            served_label.UNCONFIRMED_PART,
            served_label.SPEAKER_PART,
            served_label.AT_PART,
            served_label.OFFSET_PART,
        )
    ]
    assert order == sorted(order)
    assert "N/m:ss" in served_label.OFFSET_PART
    assert served_label.SOURCE_GONE_PART not in dec
    for part in (served_label.UNCONFIRMED_PART, served_label.SOURCE_GONE_PART):
        assert "; " not in part and not re.search(r"[\"']", part), part


def test_a_kept_decision_whose_document_left_says_source_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision a person kept after its document was removed prints no
    `source_gone=true`, or its legend part prints after the turn parts."""
    from dataclasses import replace

    from server.memory.app import decision_trust
    from server.memory.domain.lineage import REMOVAL_CAUSES

    _mined_world(monkeypatch, _quote(), files=1)
    read = decision_trust.decision_sources.edges_of_decisions

    async def kept(org: str, keys: list[Any]) -> dict[Any, Any]:
        out = await read(org, keys)
        return {
            k: [replace(e, state="kept", cause=REMOVAL_CAUSES[0]) for e in edges]
            for k, edges in out.items()
        }

    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", kept)
    dec = _pack().sections["decisions"]
    assert " link=https://zoom.us/rec/share/x source_gone=true]" in dec
    legend = dec.splitlines()[0]
    assert legend.index(served_label.SOURCE_GONE_PART) < legend.index(served_label.SPEAKER_PART)


def test_a_confirmed_or_corrected_meeting_decision_prints_no_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a meeting decision a person confirmed, or corrected and confirmed in one
    review, still reads as a lead."""
    from dataclasses import replace

    from server.memory.app import context_pack
    from server.memory.domain.review_state import Confirmation

    _mined_world(monkeypatch, _quote(), files=1)
    read = context_pack._decision_trust
    for state in ("confirmed", "corrected"):

        async def reviewed(input: Any, hits: list[Any], state: str = state) -> list[Any]:
            found = await read(input, hits)
            return [t and replace(t, confirmation=Confirmation(state=state)) for t in found]

        monkeypatch.setattr(context_pack, "_decision_trust", reviewed)
        dec = _pack().sections["decisions"]
        assert "unconfirmed" not in dec, state
        assert served_label.UNCONFIRMED_PART not in dec, state


def test_a_cut_from_the_end_keeps_the_source_gone_bracket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bracket and the label print before the text: a section cut inside the line's
    text keeps both."""
    from dataclasses import replace

    from server.memory.app import decision_trust
    from server.memory.domain.lineage import REMOVAL_CAUSES

    _mined_world(monkeypatch, _quote(), files=1)
    read = decision_trust.decision_sources.edges_of_decisions

    async def kept(org: str, keys: list[Any]) -> dict[Any, Any]:
        out = await read(org, keys)
        return {
            k: [replace(e, state="kept", cause=REMOVAL_CAUSES[0]) for e in edges]
            for k, edges in out.items()
        }

    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", kept)
    whole = _pack().sections["decisions"]
    kept_to = whole.index("(unconfirmed meeting)") + len("(unconfirmed meeting)")
    tokens = (kept_to + 16) // 4 + 2  # the cut keeps the budget less its marker
    assert tokens * 4 < len(whole)
    cut = asyncio.run(
        handle_context_pack(
            ContextPackInput(
                org="o",
                namespace="ns",
                agent="a",
                query="store",
                section_token_budgets={"decisions": tokens},
            )
        )
    ).sections["decisions"]
    assert cut.endswith("[truncated]") and len(cut) < len(whole)
    assert " source_gone=true] (unconfirmed meeting)" in cut


# ------------------------------------------------------------------ check lines

_CHECK_NUMBER = "Check the number 18% at 12:34 into the recording"
_CHECK_NAME = "Check the name Russia at 12:34 into the recording, it may be Rusk"


def _flagged_world(monkeypatch: pytest.MonkeyPatch, *, flagged: bool = True) -> None:
    """d0, a recorded decision, then d1, mined from a meeting, whose outcome has a number,
    a name and a near-term flag unless `flagged` is False."""
    from server.memory.domain.lineage import CheckFlag

    def flag(category: str, text: str, start: int, suggestion: str = "") -> CheckFlag:
        return CheckFlag(
            category=category,
            text=text,
            field="outcome",
            quote_index=None,
            char_start=start,
            char_end=start + len(text),
            offset_ms=754_000,
            said_at=None,
            suggestion=suggestion,
        )

    flags = (
        flag("number", "18%", 30),
        flag("name", "Russia", 20),
        flag("term_near", "Russia", 20, "Rusk"),
    )
    _mined_world(monkeypatch, _quote(), files=1, check_flags=flags if flagged else ())
    first = NS(**{**vars(_DECISION), "memory_key": "d0", "rank_score": 0.95})
    monkeypatch.setattr(
        "server.memory.app.search.handle_memory_search", _search_stub([first, _MINED])
    )


def _decisions(**budget: Any) -> Any:
    return asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="store", **budget)
        )
    )


def _assert_no_line_without_its_checks(text: str) -> None:
    """Every printed line of d1 is followed, past its continuation lines, by its two
    check lines; d0's line prints whole."""
    lines = text.splitlines()
    assert any(line.startswith("- [ns/d0 by=unknown]") for line in lines)
    assert "we chose clickhouse" in text
    for i, line in enumerate(lines):
        if line.startswith("- [ns/d1"):
            rest = [ln for ln in lines[i + 1 :] if not ln.startswith("  ")]
            assert rest[:2] == [_CHECK_NUMBER, _CHECK_NAME], text


def test_a_flagged_decision_prints_its_check_lines_under_its_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _flagged_world(monkeypatch)
    dec = _decisions().sections["decisions"]
    lines = dec.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("- [ns/d1"))
    assert lines[at + 1 : at + 3] == [_CHECK_NUMBER, _CHECK_NAME]
    _assert_no_line_without_its_checks(dec)


@pytest.mark.parametrize(
    ("where", "offset"),
    [
        ("holding the line but not its check lines", lambda dec: dec.index(_CHECK_NUMBER) - 2),
        ("ending inside the second check line", lambda dec: dec.index(_CHECK_NAME) + 30),
    ],
)
def test_a_section_cut_drops_a_flagged_line_with_its_check_lines(
    monkeypatch: pytest.MonkeyPatch, where: str, offset: Any
) -> None:
    _flagged_world(monkeypatch)
    whole = _decisions(section_token_budgets={"decisions": 3000}).sections["decisions"]
    tokens = (offset(whole) + 16) // 4  # the cut keeps the budget less its marker
    out = _decisions(section_token_budgets={"decisions": tokens})
    cut = out.sections["decisions"]
    assert cut.endswith("[truncated]"), where
    assert "ns/d1" not in cut and _CHECK_NUMBER not in cut and _CHECK_NAME not in cut, where
    _assert_no_line_without_its_checks(cut)
    assert out.section_meta["decisions"]["truncated"]


def test_an_unflagged_decisions_line_is_cut_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    _flagged_world(monkeypatch, flagged=False)
    whole = _decisions(section_token_budgets={"decisions": 3000}).sections["decisions"]
    assert "Check the " not in whole
    inside = whole.index("pick a store") + 4
    tokens = (inside + 16) // 4
    cut = _decisions(section_token_budgets={"decisions": tokens}).sections["decisions"]
    assert cut.endswith("[truncated]")
    assert "- [ns/d1" in cut


def test_a_pack_cut_in_a_decisions_check_lines_drops_it_from_the_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.domain.context_layout import served_item_counts

    _flagged_world(monkeypatch)
    big = {"section_token_budgets": {"decisions": 3000}}
    whole = _decisions(**big, token_budget=4000).rendered
    assert served_item_counts(whole, ["decisions"])["decisions"] == 2
    cut_at = whole.index(_CHECK_NAME) + 20
    # The pack's budget ends inside d1's second check line; the section's holds it all.
    tokens = (cut_at + 16) // 4
    assert tokens >= 200
    out = _decisions(**big, token_budget=tokens)
    assert out.truncated and out.rendered.endswith("[truncated]")
    assert "ns/d1" not in out.rendered and "Check the " not in out.rendered
    _assert_no_line_without_its_checks(out.rendered)
    assert served_item_counts(out.rendered, ["decisions"])["decisions"] == 1
