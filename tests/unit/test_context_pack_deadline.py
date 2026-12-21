"""`deadline_ms` on context.pack: the sections that finished by three quarters of it are
served, and a section still running then is left out and named."""

from __future__ import annotations

import ast
import asyncio
import inspect
import textwrap
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import request_work
from server.memory.api.models_context import ContextPackInput, ContextPackOutput
from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.memory.app import context_pack
from server.memory.app.context_pack import handle_context_pack
from server.memory.app.search_tag_filter import stamp_row_tags
from server.memory.domain.search_types import SearchHit
from server.observability import degradations

_RECORD = "- [ns/fix_record_serializer by=ana] EnumSerializer writes the member's name"
_STEPS = "- [ns/procedure_release by=ana] release: tag; build; publish"


class _Legs:
    """The memories and procedures sections of one pack: each writes its record when the
    test releases it, and says whether the pack stopped it first."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = {"memories": asyncio.Event(), "procedures": asyncio.Event()}
        self.stopped: list[str] = []
        monkeypatch.setattr(context_pack, "_pack_memories", self._section("memories", _RECORD))
        monkeypatch.setattr(context_pack, "_pack_procedures", self._section("procedures", _STEPS))

    def _section(self, name: str, body: str) -> Any:
        async def run(st: Any) -> None:
            try:
                await self.release[name].wait()
            except asyncio.CancelledError:
                self.stopped.append(name)
                raise
            cite = f"{name}:ns/{body.split()[1].split('/')[1]}"
            st.put(name, body, citations=[cite], source_count=1)

        return run


def _request(**kw: Any) -> ContextPackInput:
    return ContextPackInput(
        org="o",
        namespace="ns",
        agent="a",
        query="the serializer writes the wrong value",
        only_sections=["memories", "decisions", "procedures"],
        **kw,
    )


def _sections(out: ContextPackOutput) -> list[str]:
    return [b.section for b in out.blocks]


async def test_a_slow_section_is_left_out_and_the_finished_one_is_served_before_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    legs.release["memories"].set()  # procedures never finishes
    # The transport took the request 44.8 s ago, its token check and admission since then:
    # of the three quarters of a minute the sections have, 0.2 s are left.
    request_work.begin().began -= 44.8
    loop = asyncio.get_running_loop()
    started = loop.time()

    out = await handle_context_pack(_request(deadline_ms=60000))

    waited = loop.time() - started
    assert waited >= 0.19, "the sections have three quarters of the deadline"
    assert waited < 15, "and the last quarter is left to the answer's way back"
    assert _sections(out) == ["memories"]
    assert out.sections["memories"] == _RECORD
    assert out.blocks[0].citations == ["memories:ns/fix_record_serializer"]
    assert out.partial is True
    assert out.partial_reason == "deadline 60000 ms: procedures not finished"
    assert legs.stopped == ["procedures"], "the slow section's task is cancelled"


async def test_a_stopped_memories_section_names_the_decisions_it_would_have_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    legs.release["procedures"].set()

    out = await handle_context_pack(_request(deadline_ms=200))

    assert _sections(out) == ["procedures"]
    assert out.partial_reason == "deadline 200 ms: memories, decisions not finished"
    assert legs.stopped == ["memories"]
    # The coverage names the cut section; `decisions` is written by `memories`, no leg.
    assert out.coverage is not None and not out.coverage.complete
    assert [(leg.leg, leg.state, leg.reason) for leg in out.coverage.legs] == [
        ("memories", "cut_off", "deadline"),
        ("procedures", "searched", None),
    ]


async def test_sections_that_finish_inside_the_deadline_make_a_whole_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    for released in legs.release.values():
        released.set()

    out = await handle_context_pack(_request(deadline_ms=3000))

    assert _sections(out) == ["memories", "procedures"]
    assert (out.partial, out.partial_reason) == (False, "")
    assert legs.stopped == []
    assert out.coverage is not None and out.coverage.complete
    assert [leg.leg for leg in out.coverage.legs] == ["memories", "procedures"]


async def test_without_a_deadline_the_pack_waits_for_every_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    legs.release["memories"].set()
    loop = asyncio.get_running_loop()
    # Later than any deadline share the other tests use: nothing stops the section first.
    loop.call_later(0.3, legs.release["procedures"].set)

    out = await handle_context_pack(_request())

    assert _sections(out) == ["memories", "procedures"]
    assert (out.partial, out.partial_reason) == (False, "")
    assert legs.stopped == []


async def test_a_weekly_count_the_deadline_cuts_leaves_the_pack_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A startup pack's count of ended session and branch memories is no section: one the
    deadline cuts is stopped, names nothing in `partial_reason` and answers no count, so
    the plugin asks again at its next start."""
    legs = _Legs(monkeypatch)
    for released in legs.release.values():
        released.set()
    stopped: list[str] = []

    async def slow_count(*_a: Any) -> Any:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append("scoped_ended")
            raise

    monkeypatch.setattr(context_pack, "scoped_ended", slow_count)
    since = datetime(2026, 12, 5, tzinfo=UTC)

    out = await handle_context_pack(
        _request(mode="startup", deadline_ms=200, scoped_ended_since=since)
    )

    assert _sections(out) == ["memories", "procedures"]
    assert (out.partial, out.partial_reason, out.scoped_ended) == (False, "", None)
    assert stopped == ["scoped_ended"]


# --- `namespace_scope: taken_up` under a deadline ---------------------------------------


async def _took_up_team(input: ContextPackInput) -> list[str]:
    return ["team"]


def test_the_bound_is_a_quarter_of_the_deadline_and_at_most_300_ms() -> None:
    """Fails when the taken-up hits may hold a pack's search longer than a quarter of the
    pack's deadline, or longer than 300 ms under a longer deadline or none."""
    bounds = [context_pack._taken_up_bound(_request(deadline_ms=ms)) for ms in (400, 2000, 0)]
    assert bounds == [0.1, 0.3, 0.3]


async def test_a_cut_memories_section_names_the_taken_up_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the deadline stops a memories section whose search was sent the scope
    and `partial_reason` leaves the taken-up section out, or names it for a request
    that did not ask, or when a memories section stopped after its search answered
    leaves the taken-up section in the pack."""

    async def _never_answers(*a: Any, **k: Any) -> Any:
        await asyncio.Event().wait()

    async def _steps(st: Any) -> None:
        st.put("procedures", _STEPS, citations=["procedures:ns/procedure_release"], source_count=1)

    monkeypatch.setattr(context_pack, "_taken_up_others", _took_up_team)
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _never_answers)
    monkeypatch.setattr(context_pack, "_pack_procedures", _steps)

    out = await handle_context_pack(_request(deadline_ms=200, namespace_scope="taken_up"))
    assert _sections(out) == ["procedures"]
    assert out.partial_reason == (
        "deadline 200 ms: memories, decisions, taken_up_memories not finished"
    )

    out = await handle_context_pack(_request(deadline_ms=200))
    assert out.partial_reason == "deadline 200 ms: memories, decisions not finished"

    # The search answered and the read of the home hit's writers never does: the
    # taken-up section is left out with the memories section it is named beside.
    def _hit(namespace: str, key: str, text: str) -> _MemorySearchHit:
        return stamp_row_tags(
            _MemorySearchHit(
                namespace=namespace,
                memory_key=key,
                memory_type="semantic",
                content_excerpt=text,
                distance=0.1,
                similarity=0.9,
                rank_score=0.9,
                author="" if namespace == "ns" else "human:lee",
            ),
            (),
        )

    async def _answers(input: Any) -> MemorySearchOutput:
        return MemorySearchOutput(
            results=[_hit("ns", "fix_record_serializer", "EnumSerializer writes the name")],
            taken_up_results=[_hit("team", "team_record", "The team's serializer rule")],
            embedding_model="fake",
        )

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _answers)
    monkeypatch.setattr("server.memory.store.actors_by_key", _never_answers)
    out = await handle_context_pack(_request(deadline_ms=200, namespace_scope="taken_up"))
    assert _sections(out) == ["procedures"]
    assert "taken_up_memories" not in out.sections
    assert out.partial_reason == (
        "deadline 200 ms: memories, decisions, taken_up_memories not finished"
    )


def _stuck_team(monkeypatch: pytest.MonkeyPatch, *, home_after: float = 0.0) -> list[str]:
    """The real search over fakes: the pack's own namespace answers one row `home_after`
    seconds into its read, and the taken-up namespace `team` never answers. The list
    names each read of `team` that was held."""
    import server.memory.app.retrieval as retrieval
    from tests.unit.memory_search_fakes import install_search_fakes

    def _leg_hit(key: str, text: str) -> SearchHit:
        return SearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=text,
            distance=0.1,
            rank_score=0.9,
            version=1,
            identity=None,  # no row named: the pass reads no head, which no fake holds
        )

    env = install_search_fakes(monkeypatch)
    env.hits_by_ns["ns"] = [_leg_hit("fix_record_serializer", "EnumSerializer writes the name")]
    env.hits_by_ns["team"] = [_leg_hit("team_record", "The team's serializer rule")]
    answer = retrieval.vector_search
    held: list[str] = []

    async def _leg(q: Any, *, ch: Any = None) -> list[SearchHit]:
        if q.namespace == "team":
            held.append(q.namespace)
            await asyncio.Event().wait()
        await asyncio.sleep(home_after)
        return await answer(q, ch=ch)

    async def _no_writers(*a: Any, **k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    monkeypatch.setattr(context_pack, "_taken_up_others", _took_up_team)
    monkeypatch.setattr("server.memory.store.actors_by_key", _no_writers)
    return held


@pytest.mark.asyncio(loop_scope="function")
async def test_a_slow_taken_up_read_does_not_miss_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a taken-up namespace that never answers holds the pack past its
    deadline, costs the pack its `memories` section, is printed, or is dropped unnamed.
    The real search runs over fakes, on a clock that moves only while every task waits:
    the search holds its home answer for a quarter of the deadline at most, which ends
    before the three quarters the sections have."""
    from tests.unit.clock_fake import ManualClock, idle_time

    held = _stuck_team(monkeypatch)
    request = _request(deadline_ms=200, namespace_scope="taken_up")
    request.only_sections = ["memories"]
    loop = asyncio.get_running_loop()
    degradations.begin()

    with idle_time(loop, ManualClock(t=loop.time())):
        started = loop.time()
        out = await handle_context_pack(request)
        waited = loop.time() - started

    assert held == ["team"], "the taken-up namespace was read, and held"
    assert waited < 0.2 * 0.75, "the pack answers inside its sections' share of the deadline"
    assert (out.partial, out.partial_reason) == (False, "")
    assert "EnumSerializer writes the name" in out.sections["memories"]
    assert "taken_up_memories" not in out.sections and "team" not in out.rendered
    assert "memory.search: taken_up_namespace_dropped (team)" in degradations.current()


@pytest.mark.asyncio(loop_scope="function")
async def test_a_late_home_answer_is_served_beside_a_slow_taken_up_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pack's own namespace answers late in the sections' share of the
    deadline and the wait for a taken-up namespace that never answers runs past that
    share, which costs the pack the `memories` section its search had read in time."""
    from tests.unit.clock_fake import ManualClock, idle_time

    # The sections have 750 ms; the home read answers 50 ms before they stop.
    held = _stuck_team(monkeypatch, home_after=0.7)
    request = _request(deadline_ms=1000, namespace_scope="taken_up")
    request.only_sections = ["memories"]
    loop = asyncio.get_running_loop()
    degradations.begin()

    with idle_time(loop, ManualClock(t=loop.time())):
        started = loop.time()
        out = await handle_context_pack(request)
        waited = loop.time() - started

    assert held == ["team"], "the taken-up namespace was read, and held"
    assert (out.partial, out.partial_reason) == (False, "")
    assert "EnumSerializer writes the name" in out.sections["memories"]
    assert 0.7 <= waited < 0.75, "the home answer came late, and the pack inside its share"
    assert "taken_up_memories" not in out.sections
    assert "memory.search: taken_up_namespace_dropped (team)" in degradations.current()


async def test_a_section_that_raised_is_named_unavailable_with_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    legs.release["memories"].set()

    async def failing(st: Any) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(context_pack, "_pack_procedures", failing)
    out = await handle_context_pack(_request())

    assert out.coverage is not None and not out.coverage.complete
    assert [(leg.leg, leg.state, leg.reason) for leg in out.coverage.legs] == [
        ("memories", "searched", None),
        ("procedures", "unavailable", "INTERNAL_ERROR"),
    ]


def test_the_coverage_lists_sections_in_the_order_their_producers_run() -> None:
    """`_PACK_SECTIONS` is the producers' order; a section added to one and not the
    other would go unlisted or be listed out of order."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(context_pack._section_work)))
    [returned] = [n.value for n in ast.walk(tree) if isinstance(n, ast.Return)]
    assert isinstance(returned, ast.Dict)
    keys = tuple(k.value for k in returned.keys if isinstance(k, ast.Constant))
    assert keys == context_pack._PACK_SECTIONS


async def test_a_narrowed_pack_reads_no_conversation_or_run_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a request narrowed to one user or session the pack reads no past
    conversation and no runs manifest. Fails when either is read, or when its leg reads
    anything but skipped for `identity`: a searched leg would tell the agent that no past
    conversation or run exists."""
    from server.identity.app import request_scope
    from server.knowledge.app import session_search
    from server.memory.app import runs_manifest

    legs = _Legs(monkeypatch)
    for released in legs.release.values():
        released.set()
    read: list[str] = []

    async def conversations(_q: Any) -> Any:
        read.append("conversations")
        raise AssertionError("a narrowed pack searched past conversations")

    async def manifest(**_kw: Any) -> tuple[str, int]:
        read.append("runs")
        return "", 0

    monkeypatch.setattr(session_search, "search", conversations)
    monkeypatch.setattr(runs_manifest, "runs_manifest", manifest)
    monkeypatch.setattr(request_scope, "request_narrowed", lambda: True)
    request = _request(include_conversations=True, include_runs=True)
    request.only_sections = [*request.only_sections, "conversations", "runs"]

    out = await handle_context_pack(request)

    assert read == []
    assert out.coverage is not None and out.coverage.complete
    assert [(leg.leg, leg.state, leg.reason) for leg in out.coverage.legs] == [
        ("memories", "searched", None),
        ("procedures", "searched", None),
        ("conversations", "skipped", "identity"),
        ("runs", "skipped", "identity"),
    ]


async def test_a_section_without_the_words_it_searches_by_is_skipped_for_no_query() -> None:
    """A pack whose query holds no word long enough to index searches no conversation,
    and one with neither a query nor a situation searches no memory, procedure or
    document. Fails when one of those legs reads searched: its empty section would pass
    for a search that found nothing."""

    def legs(out: ContextPackOutput) -> list[tuple[str, str, str | None]]:
        assert out.coverage is not None
        return [(leg.leg, leg.state, leg.reason) for leg in out.coverage.legs]

    short = ContextPackInput(
        org="o",
        namespace="ns",
        agent="a",
        query="go to it",
        include_conversations=True,
        only_sections=["conversations"],
    )
    blank = ContextPackInput(
        org="o",
        namespace="ns",
        agent="a",
        include_knowledge=True,
        only_sections=["memories", "procedures", "knowledge"],
    )

    assert legs(await handle_context_pack(short)) == [("conversations", "skipped", "no_query")]
    assert legs(await handle_context_pack(blank)) == [
        ("memories", "skipped", "no_query"),
        ("procedures", "skipped", "no_query"),
        ("knowledge", "skipped", "no_query"),
    ]
