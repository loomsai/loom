"""The retirement check's sequence against ClickHouse: one memory set with its declared
entities and relations, revised to a value that states all but its first relation,
deleted, and its namespace erased, with `facts.list` and an unlabeled `facts.traverse`
from the dropped relation's head read after each step.

The writes are those `--check-retire` of `bench/local_relation_extraction.py` sends, the
revision without `entities`, and the reads are judged by that harness's `judge_retire`,
on one note of each shape the corpus's notes with several relations have. Every step is
read at once, with no wait. The relink pass is reported as having gone past every
namespace."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest

from bench import local_relation_extraction as check
from server.memory.domain.graph_relink import Cursor
from tests.integration._graph_retirement import (
    GRAPH_TABLES,
    Send,
    here,
    stored_graph_rows,
    there,
    walked,
)
from tests.integration._resources import unique_org

NS, KEY, AGENT = "retire", "note", "bench"
# One note of each shape: two relations of one head; an owner named before the service
# it owns, which has two dependencies; two dependencies named before the owner.
SHAPES = ("multi-001", "multi-002", "multi-003")


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("graph-retirement")


@pytest.fixture(autouse=True)
def swept(monkeypatch: pytest.MonkeyPatch, ch: Any) -> Iterator[None]:
    """The relink worker's cursor as this process reads it: one finished sweep that
    keyed links, so every namespace is read by row links."""
    from server.memory.app import facts, graph_support, graph_write_marks
    from server.workers import status_store

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        assert worker == "graph_relink"
        return [Cursor(1, keyed=1).text()]

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    monkeypatch.setattr(graph_support, "_REFRESH_SECONDS", 0.0)
    graph_support.forget()
    graph_write_marks._reset_for_tests()
    facts.reset_traverse_cache()
    yield
    facts.reset_traverse_cache()
    graph_support.forget()


@pytest.fixture(params=SHAPES)
def note(request: pytest.FixtureRequest) -> check.Note:
    by_id = {n.id: n for n in check.load_notes(check.FIXTURE)}
    return by_id[request.param]


async def _graph(org: str, seed: str) -> check.GraphRead:
    """What the check reads after a step, as its harness holds it: the `facts.list`
    rows, and each entity of the walk from `seed` with its hop."""
    rows = (await here("facts.list", {"org": org, "namespace": NS, "limit": 100}))["rows"]
    return rows, await walked(org, NS, seed)


async def _sequence(
    write: Send, note: check.Note, org: str, ch: Any, landed: Callable[[], Awaitable[Any]]
) -> dict[str, bool]:
    """The check's writes of `note` sent through `write`, the graph read by this process
    at once after each, and after the revision once more when `landed` returns. The
    verdict of each step, as the harness judges it."""
    written, dropped = list(note.relations), [note.relations[0]]
    kept = [r for r in written if r not in dropped]
    seed = note.text[dropped[0].head.start : dropped[0].head.end]
    scope = {"org": org, "namespace": NS, "agent": AGENT}
    reads: dict[str, check.GraphRead] = {}

    entities = sorted({note.text[e.start : e.end] for e in note.entities})
    wrote = await write(
        "memory.set",
        {**scope, "memory_key": KEY, "value": note.text}
        | {"entities": entities, "relations": check.stated_facts(note.text, written)},
    )
    reads["set"] = await _graph(org, seed)

    revised = check.stated_facts(note.text, kept)
    await write(
        "memory.update_by_id",
        {"org": org, "agent": AGENT, "memory_id": wrote["memory_id"], "relations": revised}
        | {"value": " ".join(f"{h} {t.replace('_', ' ')} {o}." for h, t, o in revised)},
    )
    reads["revise_at_once"] = await _graph(org, seed)
    await landed()
    reads["revise"] = await _graph(org, seed)

    await write("memory.delete", {**scope, "memory_key": KEY})
    reads["delete"] = await _graph(org, seed)
    # The delete wrote nothing to the graph: the erasure has rows to remove.
    stored = await stored_graph_rows(ch, org, NS)
    assert all(stored[table] for table in GRAPH_TABLES), stored

    erased = await write(
        "erasure.request",
        {"org": org, "agent": AGENT, "scope_type": "namespace", "scope_value": NS}
        | {"requester": "bench@example.com"},
    )
    assert erased["status"] == "completed", erased
    reads["erase"] = await _graph(org, seed)
    assert await stored_graph_rows(ch, org, NS) == dict.fromkeys(GRAPH_TABLES, 0)

    verdict = check.judge_retire(note.text, written, dropped, reads)
    assert set(verdict) == set(check.RETIRE_STEPS)
    # The dropped relation's end is at no hop of either walk after the revision.
    for step in ("revise_at_once", "revise"):
        hop = check.dropped_endpoint_hop(note.text, written, dropped, reads[step][1])
        assert hop is None, (step, reads[step][1])
    return verdict


async def test_set_revise_delete_erase_reads_the_graph_the_row_supports_at_each_step(
    org: str, ch: Any, note: check.Note
) -> None:
    # Fails when a read after a step serves a fact the row does not state at that step:
    # a relation the revision dropped, its end reached by the walk through another
    # entity of the replaced value, or a relation or an entity of the deleted row.
    from server.memory.app import after_write

    verdict = await _sequence(here, note, org, ch, after_write.drain)
    assert verdict == dict.fromkeys(check.RETIRE_STEPS, True)


async def test_the_same_sequence_read_at_once_on_another_process(
    org: str, ch: Any, note: check.Note
) -> None:
    # Fails when a read needs anything the process that served the write holds: the
    # suite's server serves each write and this process reads the graph the moment the
    # write answers.
    base_url = os.environ.get("LOOM_BASE_URL") or pytest.skip("needs LOOM_BASE_URL")

    async def at_once() -> None:
        return None

    async with httpx.AsyncClient(base_url=base_url, timeout=120.0) as http:
        verdict = await _sequence(there(http), note, org, ch, at_once)
    assert verdict == dict.fromkeys(check.RETIRE_STEPS, True)
