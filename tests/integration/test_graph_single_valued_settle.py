"""A single-valued relation returns to the value a live row still holds when the row
holding its current value is retired, against ClickHouse. Each test writes in its own
org and reads what `facts.list` returns; the relink pass is reported as having gone
past every namespace, so the reads serve a relation only while a live row holds it.

The cases marked `POSTGRES_ONLY` run with Postgres holding live memory: a row reaches
ClickHouse at its publication, after its commit."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from server.memory.domain.graph_relink import Cursor
from tests.integration._memory import retire_reversibly
from tests.integration._resources import unique_org
from tests.integration.same_key._rows import NS
from tests.integration.test_graph_relations_support import (
    _delete,
    _list,
    _related,
    _set,
    _until,
    _walked,
)

LONDON = ("user", "lives_in", "london")
PARIS = ("user", "lives_in", "paris")
ROME = ("user", "lives_in", "rome")

POSTGRES_ONLY = pytest.mark.skipif(
    os.environ.get("LOOM_STORAGE_AUTHORITY") != "postgres",
    reason="runs under the Postgres memory authority",
)


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("relation-settle")


@pytest.fixture(autouse=True)
def swept(monkeypatch: pytest.MonkeyPatch, ch: Any) -> Iterator[None]:
    """The relink worker's cursor as this process reads it: one finished sweep that
    keyed links, so the relation reads apply the support test."""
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
    graph_support.forget()
    facts.reset_traverse_cache()


async def _settled() -> None:
    """The settles scheduled beside the responses so far have run."""
    from server.memory.app import after_write

    await after_write.drain()


async def _homes(org: str) -> set[str]:
    """Where `facts.list` says the user lives now."""
    return {r.object for r in (await _list(org, subject="user")).rows}


async def _states(org: str, key: str, city: tuple[str, str, str], **more: Any) -> Any:
    return await _set(org, key, f"I live in {city[2].title()}", city, **more)


async def _expires(org: str, key: str) -> None:
    """The row under `key` expires by time, with no write at its expiry: its value
    stops being served at that second, and nothing takes its place."""
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app.handlers import handle_memory_touch

    assert await _homes(org) == {"paris"}
    out = await handle_memory_touch(
        MemoryTouchInput(org=org, namespace=NS, agent="bot", memory_key=key, ttl_seconds=1)
    )
    assert out.touched
    assert await _until(lambda: _homes(org), lambda got: got == set()) == set()


async def _restated(ch: Any, org: str) -> list[dict[str, Any]]:
    """The observations a settle wrote in the org's namespace."""
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT subject, relation, object, valid_to, invalid_at
        FROM loom.entity_triples
        WHERE org = {org:String} AND namespace = {ns:String}
          AND adapter_name = 'row-fallback'
        SETTINGS select_sequential_consistency = 1, apply_mutations_on_fly = 1
        """,
        params={"org": org, "ns": NS},
    )
    return rows


def _settle_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The store reads the settles make from here on, in order: "links" for the facts
    the rows link, "relations" for the observations of their relations."""
    from server.memory.store import graph_settle

    reads: list[str] = []
    linked, relation_rows = graph_settle.linked_facts, graph_settle.relation_rows

    async def counted_links(*args: Any, **kw: Any) -> Any:
        reads.append("links")
        return await linked(*args, **kw)

    async def counted_rows(*args: Any, **kw: Any) -> Any:
        reads.append("relations")
        return await relation_rows(*args, **kw)

    monkeypatch.setattr(graph_settle, "linked_facts", counted_links)
    monkeypatch.setattr(graph_settle, "relation_rows", counted_rows)
    return reads


async def test_a_single_valued_relation_returns_to_the_value_a_live_row_holds(org, ch) -> None:
    # Fails when a delete of the row holding the current value leaves the relation
    # empty though a live row still states the value the deleted one ended.
    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS)
    assert await _homes(org) == {"paris"}

    await _delete(org, "home-b")
    await _settled()
    assert await _homes(org) == {"london"}
    assert await _related(org, "user") == {"london"}
    assert await _walked(org, "user") == {"london"}
    (row,) = (await _list(org, subject="user", include_sources=True)).rows
    assert row.source_keys == ["home-a"]
    # One observation of the value, by an insert: nothing of the deleted row's is ended.
    (marker,) = await _restated(ch, org)
    assert (marker["object"], marker["valid_to"], marker["invalid_at"]) == ("london", None, None)
    open_paris = await ch.query_all(
        "SELECT count() AS n FROM loom.entity_triples WHERE org = {org:String} "
        "AND namespace = {ns:String} AND object = 'paris' AND valid_to IS NULL "
        "SETTINGS select_sequential_consistency = 1, apply_mutations_on_fly = 1",
        params={"org": org, "ns": NS},
    )
    assert open_paris[0]["n"] == 1


async def test_a_many_valued_relation_is_not_restated(org, ch, monkeypatch) -> None:
    # Fails when the settle reads the observations of a relation that holds many, or
    # states a value of it again: a delete of one row's value stops at the row's links
    # and leaves the other rows' values as they are.
    await _set(org, "likes-a", "I like jazz", ("user", "likes", "jazz"))
    await _set(org, "likes-b", "I like rock", ("user", "likes", "rock"))
    reads = _settle_reads(monkeypatch)
    await _delete(org, "likes-b")
    await _settled()
    assert reads == ["links"]
    # The sentinel: a later write landed, and no settle observation with it.
    await _set(org, "likes-c", "I like folk", ("user", "likes", "folk"))
    assert await _homes(org) == {"jazz", "folk"}
    assert await _restated(ch, org) == []


async def test_a_value_whose_row_was_also_deleted_is_not_restated(org, ch) -> None:
    # Fails when the settle brings back a value no live row holds: with both rows
    # deleted the relation stays empty.
    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS)
    await _delete(org, "home-a")
    await _settled()
    assert await _homes(org) == {"paris"}
    await _delete(org, "home-b")
    await _settled()
    await _set(org, "likes-a", "I like jazz", ("user", "likes", "jazz"))  # the sentinel
    assert await _homes(org) == {"jazz"}
    assert await _restated(ch, org) == []


async def test_the_newest_of_several_live_values_is_the_one_restated(org) -> None:
    # Fails when the settle states the oldest held value, or every held value: the
    # relation holds one value, the newest a live row still states.
    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS)
    await _states(org, "home-c", ROME)
    assert await _homes(org) == {"rome"}
    await _delete(org, "home-c")
    await _settled()
    assert await _homes(org) == {"paris"}
    # The restated value's row goes too: the next one back is stated.
    await _delete(org, "home-b")
    await _settled()
    assert await _homes(org) == {"london"}


async def test_a_restated_value_is_ended_again_when_the_retired_row_is_restored(org, ch) -> None:
    # Fails when a restored row's value and the value stated again while it was away
    # are both current. The row is retired by a tombstone a restore can undo: an
    # explicit delete cannot be restored.
    from server.memory.api.models_crud import MemoryDeleteInput, MemoryRestoreInput
    from server.memory.app.restore import handle_memory_restore

    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS)
    await retire_reversibly(
        MemoryDeleteInput(org=org, namespace=NS, agent="bot", memory_key="home-b")
    )
    await _settled()
    assert await _homes(org) == {"london"}

    out = await handle_memory_restore(
        MemoryRestoreInput(org=org, namespace=NS, agent="bot", memory_key="home-b")
    )
    assert out.restored
    await _settled()
    assert await _until(lambda: _homes(org), lambda got: got == {"paris"}) == {"paris"}
    (marker,) = await _restated(ch, org)
    assert marker["object"] == "london" and marker["valid_to"] is not None


async def test_a_row_that_holds_again_ends_the_value_restated_while_it_held_none(org) -> None:
    # Fails when a row made a holder again by a write that states nothing (a touch that
    # extends an expired row) leaves its value and the value stated again while it held
    # none both current, or leaves the older one current.
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app.handlers import handle_memory_touch

    await _set(org, "home-0", "I live in Oslo", ("user", "lives_in", "oslo"))
    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS)
    await _expires(org, "home-b")
    # A retirement that touches the relation settles it while Paris's row is expired.
    await _delete(org, "home-0")
    await _settled()
    assert await _homes(org) == {"london"}

    out = await handle_memory_touch(
        MemoryTouchInput(org=org, namespace=NS, agent="bot", memory_key="home-b", ttl_seconds=3600)
    )
    assert out.touched
    await _settled()
    assert await _until(lambda: _homes(org), lambda got: got == {"paris"}) == {"paris"}


async def test_an_expiry_sweep_settles_the_relations_of_the_rows_it_writes(org) -> None:
    # Fails when a row that expired by time leaves its relation empty after the sweep
    # wrote it: an expiry passes with no write, so the sweep's write is what settles.
    from server.memory.app import expiry

    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS, on_expire="tombstone")
    await _expires(org, "home-b")

    swept = await expiry.run_pass(expiry.ExpiryConfig(org_filter=org, namespace_filter=NS))
    assert swept.tombstoned == 1
    await _settled()
    assert await _homes(org) == {"london"}


async def test_a_retirement_of_a_row_with_no_triple_writes_nothing(org, ch, monkeypatch) -> None:
    # Fails when a delete of a row that links no fact reads more than the row's own
    # (empty) range of links, or writes to the graph.
    reads = _settle_reads(monkeypatch)
    await _set(org, "note", "The build runs on Tuesdays")
    await _delete(org, "note")
    await _settled()
    assert reads == ["links"]
    # The sentinel: a later write landed, and the graph holds its fact alone.
    await _set(org, "likes-a", "I like jazz", ("user", "likes", "jazz"))
    stored = await ch.query_all(
        "SELECT DISTINCT object FROM loom.entity_triples WHERE org = {org:String} "
        "AND namespace = {ns:String} AND provenance != 'facet' "
        "SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    assert [r["object"] for r in stored] == ["jazz"]


async def test_a_settle_lost_with_its_process_serves_nothing_until_the_next_one(
    org, monkeypatch
) -> None:
    # Fails when a delete whose settle never ran (the process died after the tombstone)
    # serves the deleted value, or when the next retirement that touches the relation
    # leaves it empty.
    from server.core import ch as ch_module

    await _set(org, "home-0", "I live in Oslo", ("user", "lives_in", "oslo"))
    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS)

    # The process dies once the tombstone is in: nothing it would do after runs.
    with monkeypatch.context() as died:
        died.setattr(ch_module, "_INSERT_OBSERVERS", [])
        await _delete(org, "home-b")
    await _settled()
    assert await _homes(org) == set()

    await _delete(org, "home-0")
    await _settled()
    assert await _homes(org) == {"london"}


async def test_concurrent_deletes_of_the_rows_holding_the_current_value_leave_one_value(
    org, ch
) -> None:
    # Fails when deletes that land together leave the relation with no value though a
    # live row holds one, or with more than one. Forty rows hold the current value and
    # are deleted four calls at a time: the process's ClickHouse pool refuses the
    # statements of eight such deletes at once, with or without a settle.
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.app import after_write
    from server.memory.app.bulk_set import handle_memory_bulk_set

    await _states(org, "home-a", LONDON)
    holders = [f"paris-{i}" for i in range(40)]
    out = await handle_memory_bulk_set(
        MemoryBulkSetInput(
            org=org,
            namespace=NS,
            agent="bot",
            entries=[
                _BulkSetEntry(memory_key=key, value=f"I live in Paris, note {i}", relations=[PARIS])
                for i, key in enumerate(holders)
            ],
        )
    )
    assert len(out.written) == len(holders)
    await after_write.drain()
    assert await _homes(org) == {"paris"}

    gate = asyncio.Semaphore(4)

    async def delete(key: str) -> None:
        async with gate:
            await _delete(org, key)

    await asyncio.gather(*(delete(key) for key in holders))
    await _settled()
    assert await _homes(org) == {"london"}
    assert {r["object"] for r in await _restated(ch, org)} == {"london"}


async def test_a_row_restored_while_its_retirement_is_settled_leaves_one_value(
    org, ch, monkeypatch
) -> None:
    # Fails when a restore that lands after a retirement's settle read the relation and
    # before it wrote leaves the restored row's value and the value stated again both
    # current: the settle found Paris held by no row, and it is held when London lands.
    from server.core import ch as ch_module
    from server.memory.api.models_crud import MemoryDeleteInput, MemoryRestoreInput
    from server.memory.app import graph_undo, triple_projections
    from server.memory.app.projection_errors import ProjectionScope
    from server.memory.app.restore import handle_memory_restore

    await _states(org, "home-a", LONDON)
    paris = await _states(org, "home-b", PARIS)
    # The retirement schedules no settle: the test runs it, with the restore between
    # its reads and its write.
    with monkeypatch.context() as unscheduled:
        unscheduled.setattr(ch_module, "_INSERT_OBSERVERS", [])
        await retire_reversibly(
            MemoryDeleteInput(org=org, namespace=NS, agent="bot", memory_key="home-b")
        )
    reopen, first = graph_undo.reopen_held_facts, iter([True])

    async def restored_first(*args: Any, **kw: Any) -> None:
        if next(first, False):  # the settle's call; the restore's own goes straight on
            out = await handle_memory_restore(
                MemoryRestoreInput(org=org, namespace=NS, agent="bot", memory_key="home-b")
            )
            assert out.restored
            await _settled()
        await reopen(*args, **kw)

    monkeypatch.setattr(graph_undo, "reopen_held_facts", restored_first)
    scope = ProjectionScope(org=org, namespace=NS, agent="", user_id="")
    await triple_projections.settle_single_valued(scope, [paris.memory_id], repair=False, ch=ch)

    assert await _until(lambda: _homes(org), lambda got: got == {"paris"}) == {"paris"}
    (marker,) = await _restated(ch, org)
    assert marker["object"] == "london" and marker["valid_to"] is not None


@POSTGRES_ONLY
async def test_a_delete_under_postgres_is_settled_by_the_process_that_publishes_it(org, ch) -> None:
    # Fails when, with Postgres holding live memory, the publication of a deleted row to
    # ClickHouse schedules no settle: the relation reads empty though a live row states
    # London.
    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS)
    assert await _homes(org) == {"paris"}

    await _delete(org, "home-b")
    # The server's publication lane sends the delete to ClickHouse, so the settle runs in
    # the server, after the delete answered here.
    assert await _until(lambda: _homes(org), lambda got: got == {"london"}) == {"london"}
    (marker,) = await _restated(ch, org)
    assert (marker["object"], marker["valid_to"], marker["invalid_at"]) == ("london", None, None)


async def _extended(org: str) -> None:
    """A touch extends the expired row under `home-b`."""
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app.handlers import handle_memory_touch

    out = await handle_memory_touch(
        MemoryTouchInput(org=org, namespace=NS, agent="bot", memory_key="home-b", ttl_seconds=3600)
    )
    assert out.touched


async def _demoted(org: str) -> None:
    """The expiry pass demotes the expired row under `home-b`: it is live again."""
    from server.memory.app import expiry

    swept = await expiry.run_pass(expiry.ExpiryConfig(org_filter=org, namespace_filter=NS))
    assert swept.demoted == 1


@POSTGRES_ONLY
@pytest.mark.parametrize("held_again", [_extended, _demoted])
async def test_a_row_that_holds_again_under_postgres_is_settled_once_it_is_published(
    org, monkeypatch, held_again: Callable[[str], Awaitable[None]]
) -> None:
    # Fails when the settle of a row that holds again runs at its commit: the row is not
    # in ClickHouse yet, so the settle finds no live row holding Paris and repairs
    # nothing, and London and Paris are both current once the row is published. Each
    # publication here waits for the tasks scheduled before it, as a slow flush does.
    from server.memory.app import after_write
    from server.memory.store import pg_publish

    await _set(org, "home-0", "I live in Oslo", ("user", "lives_in", "oslo"))
    await _states(org, "home-a", LONDON)
    await _states(org, "home-b", PARIS, on_expire="demote")
    await _expires(org, "home-b")
    # A retirement that touches the relation settles it while Paris's row is expired, in
    # the server, whose publication lane sends the delete.
    await _delete(org, "home-0")
    assert await _until(lambda: _homes(org), lambda got: got == {"london"}) == {"london"}

    publish = pg_publish.publish

    async def published_late(*args: Any, **kw: Any) -> None:
        await after_write.drain()
        await publish(*args, **kw)

    monkeypatch.setattr(pg_publish, "publish", published_late)
    await held_again(org)
    await _settled()
    assert await _until(lambda: _homes(org), lambda got: got == {"paris"}) == {"paris"}
