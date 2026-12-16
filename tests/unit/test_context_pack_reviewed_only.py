"""`context.pack` with `reviewed_only`: the sections written from the memory search are
filtered by it before the cut; every other section is not produced, and the ones the
request asked for are named in `section_meta` and in the last line of `rendered`."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import knowledge_search, source_access
from server.memory.api.models_context import ContextPackInput, ContextPackOutput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app import context_pack
from server.memory.app.context_pack import handle_context_pack
from server.memory.app.search_tag_filter import stamp_row_tags
from server.memory.domain.context_layout import _ordered_section_names
from server.observability import degradations

# The producers of the sections a filtered pack leaves out, by section.
PRODUCERS = {
    "skills": "_pack_skills",
    "other_namespaces": "_pack_other_namespaces",
    "working_memory": "_pack_working_memory",
    "profile": "_pack_profile",
    "namespace_health": "_advisory_health",
    "namespace_guide": "_pack_namespace_guide",
    "mentor": "_advisory_mentor",
    "memory_stack": "_pack_memory_stack",
    "procedures": "_pack_procedures",
    "knowledge": "_pack_knowledge",
    "conversations": "_pack_conversations",
    "runs": "_pack_runs",
}
LEFT_OUT = {"skipped": "reviewed_only"}
FACT = "Deploys go out on Tuesday and Thursday"
DECISION = "We chose one store for vectors and text"
TAKEN_UP = "The team freezes deploys in the last week of a quarter"


def _hit(namespace: str, key: str, text: str, memory_type: str = "semantic") -> _MemorySearchHit:
    return stamp_row_tags(
        _MemorySearchHit(
            namespace=namespace,
            memory_key=key,
            memory_type=memory_type,  # type: ignore[arg-type]
            content_excerpt=text,
            distance=0.1,
            similarity=0.9,
            rank_score=0.9,
            author="" if namespace == "ns" else "human:lee",
        ),
        (),
    )


class _Pack:
    """A pack over stand-ins: the memory search answers reviewed rows and records its
    inputs, and every other read records that it ran and fails."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, long_fact: str = "") -> None:
        self.searches: list[MemorySearchInput] = []
        self.ran: list[str] = []
        self.search_error: Exception | None = None
        self._fact = long_fact or FACT

        for section, producer in PRODUCERS.items():
            monkeypatch.setattr(context_pack, producer, self._must_not_run(section))
        monkeypatch.setattr(
            context_pack, "_pack_startup_recall", self._must_not_run("startup_recall")
        )
        monkeypatch.setattr(
            knowledge_search, "resolve_search", self._must_not_run("knowledge_scope")
        )
        monkeypatch.setattr(source_access, "prepare", self._must_not_run("source_access"))
        monkeypatch.setattr(
            "server.memory.app.decision._decision_records", self._must_not_run("decision_records")
        )
        monkeypatch.setattr("server.memory.app.search.handle_memory_search", self._search)
        monkeypatch.setattr("server.memory.store.actors_by_key", self._no_writers)
        monkeypatch.setattr(context_pack, "_taken_up_others", self._took_up)

    def _must_not_run(self, name: str) -> Any:
        def run(*a: Any, **k: Any) -> Any:
            # Recorded when called, not when awaited: a producer that is started and
            # never awaited is still one that ran.
            self.ran.append(name)
            raise AssertionError(f"{name} ran under reviewed_only")

        return run

    async def _search(self, input: MemorySearchInput) -> MemorySearchOutput:
        self.searches.append(input)
        if self.search_error is not None:
            raise self.search_error
        return MemorySearchOutput(
            results=[
                _hit("ns", "deploy_days", self._fact),
                _hit("ns", "store_choice", DECISION, "decision"),
            ],
            taken_up_results=(
                [_hit("team", "freeze", TAKEN_UP)] if input.namespace_scope == "taken_up" else []
            ),
            embedding_model="fake",
        )

    @staticmethod
    async def _no_writers(*a: Any, **k: Any) -> dict[Any, Any]:
        return {}

    @staticmethod
    async def _took_up(input: ContextPackInput) -> list[str]:
        return ["team"]


def _request(**kw: Any) -> ContextPackInput:
    return ContextPackInput(
        **{
            "org": "o",
            "namespace": "ns",
            "agent": "a",
            "query": "when do we deploy",
            "reviewed_only": True,
            **kw,
        }
    )


def _named(out: ContextPackOutput) -> list[str]:
    return [name for name, meta in out.section_meta.items() if meta == LEFT_OUT]


async def test_each_section_is_filtered_or_left_out_and_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a producer of a left-out section runs, when one of them has a body, a
    block or no name, or when a section the memory search writes is missing."""
    pack = _Pack(monkeypatch)
    out = await handle_context_pack(
        _request(
            include_knowledge=True,
            include_conversations=True,
            include_runs=True,
            namespace_scope="taken_up",
        )
    )

    assert pack.ran == []
    blocks = {b.section for b in out.blocks}
    # Written from the filtered search's hits.
    assert FACT in out.sections["memories"]
    assert DECISION in out.sections["decisions"]
    assert TAKEN_UP in out.sections["taken_up_memories"]
    assert blocks == {"memories", "decisions", "taken_up_memories"}
    for name in ("memories", "decisions", "taken_up_memories"):
        assert "skipped" not in out.section_meta[name], name
    # Left out and named, one assertion a section.
    assert out.section_meta["skills"] == LEFT_OUT and "skills" not in out.sections
    assert out.section_meta["other_namespaces"] == LEFT_OUT
    assert "other_namespaces" not in out.sections
    assert out.section_meta["working_memory"] == LEFT_OUT and "working_memory" not in out.sections
    assert out.section_meta["profile"] == LEFT_OUT and "profile" not in out.sections
    assert out.section_meta["namespace_health"] == LEFT_OUT
    assert "namespace_health" not in out.sections
    assert out.section_meta["namespace_guide"] == LEFT_OUT
    assert "namespace_guide" not in out.sections
    assert out.section_meta["mentor"] == LEFT_OUT and "mentor" not in out.sections
    assert out.section_meta["memory_stack"] == LEFT_OUT and "memory_stack" not in out.sections
    assert out.section_meta["procedures"] == LEFT_OUT and "procedures" not in out.sections
    assert out.section_meta["knowledge"] == LEFT_OUT and "knowledge" not in out.sections
    assert out.section_meta["conversations"] == LEFT_OUT and "conversations" not in out.sections
    assert out.section_meta["runs"] == LEFT_OUT and "runs" not in out.sections
    assert set(_named(out)) == set(PRODUCERS)
    assert out.section_count == 3


async def test_the_pack_passes_the_field_to_every_memory_search_it_makes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `MemorySearchInput` built by the pack lacks the field or asks for
    unmatched chunks, which the review check does not cover."""
    pack = _Pack(monkeypatch)
    for mode in ("startup", "task", "debug", "handoff"):
        await handle_context_pack(_request(mode=mode, include_chunks=True))
    assert len(pack.searches) == 4
    assert all(s.reviewed_only for s in pack.searches)
    assert [s.include_top_n_unmatched for s in pack.searches] == [0, 0, 0, 0]

    # Without the field the same request asks for the chunks: the field alone drops them.
    monkeypatch.setattr(context_pack, "_gather_sections", _memories_only)
    await handle_context_pack(_request(reviewed_only=False, include_chunks=True))
    assert pack.searches[-1].reviewed_only is False
    assert pack.searches[-1].include_top_n_unmatched == 20


async def _memories_only(st: Any, request: Any, plan: Any, until: Any = None) -> Any:
    """An unfiltered pack's sections with the memory search alone."""
    await context_pack._pack_memories(st)
    return None, None


async def test_a_pack_with_no_query_leaves_memories_out_and_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the startup recall, a listing no review check filters, is served under
    the field, or is left out without a name."""
    pack = _Pack(monkeypatch)
    out = await handle_context_pack(_request(query="", mode="startup", only_sections=["memories"]))
    assert pack.ran == [] and pack.searches == []
    assert out.sections == {} and out.blocks == []
    assert out.section_meta == {"memories": LEFT_OUT}
    assert out.rendered == "Left out (reviewed_only): memories"


async def test_a_decision_line_is_the_reviewed_hits_text_and_reads_no_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the decision record is read by key: it may be another writer's row, or
    may have changed after the review."""
    pack = _Pack(monkeypatch)
    with degradations.unit():
        out = await handle_context_pack(_request(only_sections=["memories", "decisions"]))
        notes = degradations.current()
    assert "decision_records" not in pack.ran
    assert out.sections["decisions"] == f"- [ns/store_choice by=unknown] {DECISION}"
    # The record was not asked for; a read that failed would say so here.
    assert not any("decision_records_unread" in note for note in notes)


async def test_only_sections_the_request_asked_for_are_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a section outside `only_sections`, or one whose `include_*` flag is
    off, is named as left out: the request never asked for it."""
    _Pack(monkeypatch)
    out = await handle_context_pack(
        _request(only_sections=["memories", "profile", "knowledge", "runs"], include_runs=True)
    )
    # `knowledge` is wanted and its flag is off; `conversations` has neither.
    assert _named(out) == ["profile", "runs"]

    out = await handle_context_pack(_request())
    flagged = {"knowledge", "conversations", "runs"}
    assert set(_named(out)) == set(PRODUCERS) - flagged
    # A pack with a query serves `memories`, so it is not named.
    assert "memories" not in _named(out)


async def test_rendered_names_the_sections_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the last line is missing, names a section in another order than the
    pack's blocks, or is printed for a pack that left nothing out."""
    _Pack(monkeypatch)
    order = ["runs", "profile", "memories"]
    out = await handle_context_pack(
        _request(
            only_sections=["memories", "profile", "working_memory", "runs"],
            include_runs=True,
            block_order=order,
        )
    )
    names = [n for n in _ordered_section_names(order) if n in ("runs", "profile", "working_memory")]
    assert names[:2] == ["runs", "profile"]
    last = out.rendered.rsplit("\n", 1)[-1]
    assert last == f"Left out (reviewed_only): {', '.join(names)}"
    assert out.rendered.endswith(f"</memories>\n\n{last}")
    assert out.tokens_estimate == max(1, len(out.rendered) // 4)

    out = await handle_context_pack(_request(only_sections=["memories", "decisions"]))
    assert "Left out" not in out.rendered and _named(out) == []


async def test_the_line_survives_a_budget_that_cuts_the_sections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the cut falls in the line, or when the line makes the pack longer than
    its character budget."""
    _Pack(monkeypatch, long_fact="Deploys go out on Tuesday and Thursday. " * 60)
    out = await handle_context_pack(
        _request(token_budget=200, section_token_budgets={"memories": 2000})
    )
    line = "Left out (reviewed_only): " + ", ".join(_named(out))
    assert len(_named(out)) == 9
    assert out.truncated
    assert out.rendered.endswith(f"...[truncated]\n\n{line}")
    assert len(out.rendered) <= 200 * 4


async def test_a_failed_memory_search_leaves_no_unfiltered_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pack whose filtered search failed serves anything in its place."""
    pack = _Pack(monkeypatch)
    pack.search_error = RuntimeError("the review read failed")
    with degradations.unit():
        out = await handle_context_pack(_request(only_sections=["memories", "decisions"]))
        notes = degradations.current()
    assert out.sections == {} and out.rendered == "" and pack.ran == []
    assert any("memories_dropped" in note for note in notes)
