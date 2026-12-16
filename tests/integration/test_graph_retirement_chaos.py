"""Graph reads when a delete meets a fault or a race, on two Loom processes that share
one ClickHouse. This process serves an op through its handler and reads the graph, told
that the relink pass has gone past every namespace. The other process is the suite's
server, or a server a case starts behind a fault proxy, which holds ClickHouse's answer
to the tombstone's insert while the case kills the server or stops waiting for it.

Every case states its facts about one subject in its own org and expects no read to
serve a fact whose only row is deleted: `facts.list`, `facts.related`, a walk over pairs
and a walk over relations. The last case is the load test: 100 rows set, revised and
deleted by 20 writers, with a list and a walk of the writer's subject begun after
every write that answered."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from functools import partial
from typing import Any

import httpx
import pytest

from server.memory.domain.graph_relink import Cursor
from tests.integration._eventually import eventually
from tests.integration._fault_proxy import FaultProxy
from tests.integration._graph_retirement import (
    WAIT_S,
    Refused,
    Send,
    here,
    listed,
    there,
    walked,
)
from tests.integration._resources import ch_target, unique_org
from tests.integration._spawn import loom_server

pytestmark = [pytest.mark.recovery, pytest.mark.slow]

NS, AGENT = "retire-chaos", "bot"
# The head of the statement the client sends for an insert into the memory table.
MEMORY_INSERT = b"INSERT INTO loom.memory ("
# How long the proxy holds an answer: longer than any case waits on it, seconds.
HOLD_S = 120.0
# The load test: each writer's rows are one subject's, read after each of its writes answers.
# A row is deleted by a call of its own, so the rows a writer has set the test's run time.
WRITERS, ROWS_EACH = 20, 5
# How long the load test sends an op again to a process that answers it is busy, seconds.
TAKEN_S = 300.0


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("graph-chaos")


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


@pytest.fixture
async def server(control_plane_url: str) -> AsyncIterator[Send]:
    """An op sent to the suite's server."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120.0) as http:
        yield there(http)


@dataclass
class Fragile:
    """A Loom server of its own process whose ClickHouse answers pass through `proxy`."""

    proxy: FaultProxy
    url: str
    pid: int

    async def delete_held_at_its_tombstone(
        self, http: httpx.AsyncClient, ch: Any, body: dict[str, Any]
    ) -> Any:
        """A `memory.delete` sent to this server, returned as a task once the proxy
        holds ClickHouse's answer to the tombstone's insert and ClickHouse serves the
        tombstone: it is stored, and the server has not read that it is."""
        self.proxy.match, self.proxy.hold_s, self.proxy.mode = MEMORY_INSERT, HOLD_S, "hold"
        sent = asyncio.create_task(http.post("/v1/memory.delete", json=body))
        await asyncio.wait_for(self.proxy.held.wait(), WAIT_S)
        await eventually(
            lambda: _tombstoned(ch, body), max_wait=WAIT_S, description="the tombstone is stored"
        )
        return sent


@pytest.fixture
async def fragile() -> AsyncIterator[Fragile]:
    target = ch_target()
    if target["secure"]:
        pytest.skip("the fault proxy matches a statement's text, which TLS hides")
    proxy = FaultProxy(target["host"], target["port"])
    await proxy.start()
    env = {
        "LOOM_CH_HOST": "127.0.0.1",
        "LOOM_CH_PORT": str(proxy.port),
        "LOOM_AUTH_REQUIRED": "false",
        "LOOM_BACKGROUND_WORKERS": "off",
        "LOOM_INSTANCE_LABEL": "it:graph-chaos",
    }
    # The server starts on a thread: its statements pass through the proxy on this loop.
    running = loom_server("graph-chaos", env)
    url = await asyncio.to_thread(running.__enter__)
    try:
        async with httpx.AsyncClient(base_url=url, timeout=10.0) as http:
            health = (await http.get("/v1/health")).json()
        pid = int(str(health["instance"]).rsplit(":", 1)[1])  # `hostname:pid`
        assert pid != os.getpid()
        yield Fragile(proxy, url, pid)
    finally:
        # The server first: its closed sockets end the answers the proxy still holds.
        await asyncio.to_thread(running.__exit__, None, None, None)
        await proxy.stop()


async def _tombstoned(ch: Any, body: dict[str, Any]) -> bool:
    """Whether the newest version ClickHouse holds of the row `body` names is a tombstone."""
    rows = await ch.query_all(
        "SELECT tombstoned_at IS NOT NULL AS gone FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}"
        " AND memory_key = {key:String} SETTINGS select_sequential_consistency = 1",
        params={
            "org": body["org"],
            "ns": body["namespace"],
            "agent": body["agent"],
            "key": body["memory_key"],
        },
    )
    return bool(rows) and all(r["gone"] for r in rows)


def _scope(org: str) -> dict[str, Any]:
    return {"org": org, "namespace": NS, "agent": AGENT}


def _entry(key: str, subject: str, verb: str, thing: str) -> dict[str, Any]:
    """A row that names `subject` and `thing` and states one relation between them."""
    return {
        "memory_key": key,
        "value": f"{subject.capitalize()} {verb} {thing}",
        "entities": [subject, thing],
        "relations": [[subject, verb, thing]],
    }


async def _rows(org: str, *entries: dict[str, Any]) -> None:
    """One `memory.bulk_set` of `entries` served by this process, its graph rows landed."""
    from server.memory.app import after_write

    await here("memory.bulk_set", {**_scope(org), "entries": list(entries)})
    await after_write.drain()


async def _served(org: str, subject: str = "alice") -> set[str]:
    """Every entity a graph read of this process ties to `subject`: the objects of the
    relations `facts.list` lists, the neighbours `facts.related` returns, and the nodes
    of a walk over pairs and of a walk over relations."""
    related = await here("facts.related", {"org": org, "namespace": NS, "entity": subject})
    return (
        {thing for _, _, thing in await listed(org, NS, subject=subject)}
        | {str(r["entity"]) for r in related["related"]}
        | set(await walked(org, NS, subject, top_k_per_hop=100))
        | set(await walked(org, NS, subject, labeled=True, top_k_per_hop=100))
    )


async def _team(org: str) -> None:
    """Two rows, each naming alice with one other entity and relating the two."""
    await _rows(
        org,
        _entry("pairing", "alice", "pairs_with", "bob"),
        _entry("mentoring", "alice", "mentors", "cara"),
    )
    assert await _served(org) == {"bob", "cara"}


@pytest.mark.lite_zero_server_uuid  # starts a Loom server of its own
async def test_a_server_killed_after_a_tombstone_serves_none_of_the_rows_facts(
    org: str, ch: Any, fragile: Fragile
) -> None:
    # Fails when hiding a deleted row's facts needs anything its server does after the
    # tombstone is stored: the server is killed before it reads that the insert landed,
    # so it closed no relation, ended no pair and recorded no write mark.
    await _team(org)
    async with httpx.AsyncClient(base_url=fragile.url, timeout=HOLD_S) as http:
        sent = await fragile.delete_held_at_its_tombstone(
            http, ch, {**_scope(org), "memory_key": "mentoring"}
        )
        os.kill(fragile.pid, signal.SIGKILL)
        with pytest.raises(httpx.HTTPError):
            await sent

    assert await _served(org) == {"bob"}
    path = await here(
        "facts.path", {"org": org, "namespace": NS, "entity_a": "alice", "entity_b": "cara"}
    )
    assert path["found"] is False


@pytest.mark.lite_zero_server_uuid  # starts a Loom server of its own
async def test_a_delete_retried_after_a_timeout_serves_none_of_the_rows_facts(
    org: str, ch: Any, fragile: Fragile, server: Send
) -> None:
    # Fails when a retried delete that finds its row gone leaves that row's facts
    # served: the first delete stored its tombstone and its caller stopped waiting, so
    # the retry on another process answers `found: false` and writes nothing.
    await _team(org)
    body = {**_scope(org), "memory_key": "mentoring"}
    async with httpx.AsyncClient(base_url=fragile.url, timeout=HOLD_S) as http:
        sent = await fragile.delete_held_at_its_tombstone(http, ch, body)
        sent.cancel()  # the caller stops waiting, as at its timeout
        with contextlib.suppress(asyncio.CancelledError):
            await sent
        retried = await server("memory.delete", body)

    assert (retried["tombstoned"], retried["found"]) == (False, False)
    assert await _served(org) == {"bob"}


async def test_two_deletes_of_rows_that_share_a_fact_retract_it_when_both_are_in(
    org: str, server: Send
) -> None:
    # Fails when one delete of two rows that state a fact retracts it, or when two
    # deletes that run at once on two processes each leave it to the other row: eight
    # deletes, four on each process, of the two rows behind each of four facts.
    spokes = [f"spoke{i:02d}" for i in range(5)]
    await _rows(
        org,
        *(
            _entry(f"{half}-{spoke}", "alice", "files", spoke)
            for spoke in spokes
            for half in ("first", "second")
        ),
    )
    assert await _served(org) == set(spokes)
    alone, raced = spokes[0], spokes[1:]

    # One of its two rows deleted: the fact stays, with the other row as its source.
    out = await server("memory.delete", {**_scope(org), "memory_key": f"first-{alone}"})
    assert out["tombstoned"]
    assert await _served(org) == set(spokes)
    sourced = await here(
        "facts.list",
        {"org": org, "namespace": NS, "object": alone, "include_sources": True},
    )
    assert [row["source_keys"] for row in sourced["rows"]] == [[f"second-{alone}"]]

    answers = await asyncio.gather(
        *(
            send("memory.delete", {**_scope(org), "memory_key": f"{half}-{spoke}"})
            for spoke in raced
            for half, send in (("first", server), ("second", here))
        )
    )
    assert all(answer["tombstoned"] for answer in answers)
    assert await _served(org) == {alone}

    out = await here("memory.delete", {**_scope(org), "memory_key": f"second-{alone}"})
    assert out["tombstoned"]
    assert await _served(org) == set()


async def test_a_revision_racing_a_delete_of_the_same_row_leaves_no_fact_of_either_value(
    org: str, ch: Any, server: Send, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a revision's projection that lands after its row was deleted on
    # another process serves the new value's facts, or the replaced value's; and when
    # a revision sent after the delete writes a value.
    from server.memory.app import after_write, update

    await _rows(
        org,
        _entry("late", "alice", "files", "report"),
        _entry("early", "alice", "files", "ledger"),
    )
    assert await _served(org) == {"report", "ledger"}
    ids = {
        key: (await here("memory.get", {**_scope(org), "memory_key": key}))["memory_id"]
        for key in ("late", "early")
    }

    def revision(key: str, thing: str) -> dict[str, Any]:
        return {
            "org": org,
            "memory_id": ids[key],
            "value": f"Alice reads {thing}",
            "entities": ["alice", thing],
            "relations": [["alice", "reads", thing]],
        }

    # The delete first: the revision finds no row and writes nothing.
    out = await server("memory.delete", {**_scope(org), "memory_key": "early"})
    assert out["tombstoned"]
    assert (await here("memory.update_by_id", revision("early", "digest")))["updated"] is False
    assert await _served(org) == {"report"}

    # The revision first, held between its row and its graph rows: the delete lands on
    # the other process, then the projection of the new value.
    stored, release = asyncio.Event(), asyncio.Event()
    project = update._revised_edges

    async def held(*args: Any, **kwargs: Any) -> Any:
        stored.set()
        await release.wait()
        return await project(*args, **kwargs)

    monkeypatch.setattr(update, "_revised_edges", held)
    revising = asyncio.create_task(here("memory.update_by_id", revision("late", "summary")))
    await asyncio.wait_for(stored.wait(), WAIT_S)
    out = await server("memory.delete", {**_scope(org), "memory_key": "late"})
    assert out["tombstoned"]
    release.set()
    assert (await revising)["updated"] is True
    await after_write.drain()

    # The late projection landed: the new value's relation is linked to the row.
    (links,) = await ch.query_all(
        "SELECT count() AS n FROM loom.entity_triple_rows"
        " WHERE org = {org:String} AND namespace = {ns:String} AND object = 'summary'"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    assert int(links["n"]) >= 1
    assert await _served(org) == set()
    assert (await here("memory.get", {**_scope(org), "memory_key": "late"}))["found"] is False


class _HeldInsert:
    """A client that holds its first insert into `table` until `release` is set."""

    def __init__(self, ch: Any, table: str) -> None:
        self._ch, self._table = ch, table
        self.reached, self.release = asyncio.Event(), asyncio.Event()
        self.rows = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> Any:
        if table == self._table and not self.reached.is_set():
            self.rows = len(rows)
            self.reached.set()
            await self.release.wait()
        return await self._ch.insert(table, rows, **kw)


async def test_a_delete_during_a_backfill_pass_is_not_undone_by_the_pass(
    org: str, ch: Any, server: Send
) -> None:
    # Fails when a link the relink pass writes for a row it read as live serves that
    # row's fact after the row was deleted while the pass ran.
    from server.memory.app.graph_relink import relink_namespace
    from tests.integration.same_key._rows import NS as LEGACY_NS
    from tests.integration.same_key._rows import USER, _legacy_stated

    knows_bob, knows_cara = ("alice", "know", "bob"), ("alice", "know", "cara")
    await _legacy_stated(ch, org, "Alice knows Bob", knows_bob, "kept")
    await _legacy_stated(ch, org, "Alice knows Cara", knows_cara, "gone")
    # Neither row is linked to its relation yet, so neither relation is served.
    assert await listed(org, LEGACY_NS) == set()

    held = _HeldInsert(ch, "loom.entity_triple_rows")
    sweep = asyncio.create_task(relink_namespace(held, Cursor(0, org, LEGACY_NS)))
    await asyncio.wait_for(held.reached.wait(), WAIT_S)
    out = await server(
        "memory.delete",
        {"org": org, "namespace": LEGACY_NS, "agent": AGENT, "user_id": USER}
        | {"session_id": "s0", "memory_key": "gone"},
    )
    assert out["tombstoned"]
    held.release.set()
    await sweep

    # The pass linked both rows, the deleted one at the value it read before the delete.
    assert held.rows == 2
    assert await listed(org, LEGACY_NS) == {knows_bob}
    await relink_namespace(ch, Cursor(0, org, LEGACY_NS))
    assert await listed(org, LEGACY_NS) == {knows_bob}


async def test_an_older_build_beside_the_new_one_writes_rows_the_new_one_reads(
    org: str, ch: Any, server: Send
) -> None:
    # Fails when a relation the build before wrote during a rollout, linked to its
    # row's key only, is served before a relink pass links it to the row, is not served
    # after that pass, or stays served once the row is deleted.
    from server.core.datetimes import naive_utc_now
    from server.memory.app.graph_relink import relink_namespace
    from tests.integration.same_key._rows import NS as LEGACY_NS
    from tests.integration.same_key._rows import USER, _legacy_stated

    knows = ("alice", "know", "bob")
    await _legacy_stated(ch, org, "Alice knows Bob", knows, "older", written=naive_utc_now())
    assert await listed(org, LEGACY_NS) == set()

    await relink_namespace(ch, Cursor(0, org, LEGACY_NS))
    assert await listed(org, LEGACY_NS) == {knows}

    # No pass follows the delete: the read tests the row the pass linked.
    out = await server(
        "memory.delete",
        {"org": org, "namespace": LEGACY_NS, "agent": AGENT, "user_id": USER}
        | {"session_id": "s0", "memory_key": "older"},
    )
    assert out["tombstoned"]
    assert await listed(org, LEGACY_NS) == set()


async def _taken(call: Callable[[], Awaitable[Any]]) -> tuple[Any, int]:
    """The answer of `call()` and how often a process refused it first. A busy process
    answers 503, which tells its caller to send the op again: its ClickHouse connections
    are all in use, or the namespace's write fence did not admit the write in time. Any
    other refusal, or one that outlasts `TAKEN_S`, is raised."""
    from server.core.errors import LoomServerError

    refused, deadline = 0, asyncio.get_running_loop().time() + TAKEN_S
    while True:
        try:
            return await call(), refused
        except (LoomServerError, Refused) as e:
            status = e.status if isinstance(e, Refused) else e.status_code
            if status != 503 or asyncio.get_running_loop().time() >= deadline:
                raise
        refused += 1
        await asyncio.sleep(0.1 * min(refused, 10))


async def test_no_read_serves_a_deleted_rows_fact_while_twenty_writers_set_revise_and_delete(
    org: str, server: Send
) -> None:
    # Fails when a list or a walk that begins after a delete or a revision answered
    # still serves the fact the row stated before it, under writes from 20 writers on
    # two processes, or when the namespace lists a relation once every row is deleted.
    from server.memory.app import after_write

    retired: set[str] = set()  # the things whose row was revised away or deleted
    # One read for each write that answered, begun at the answer: its writer does not
    # wait for it, so it runs beside that writer's next writes.
    reads: list[asyncio.Task[set[str]]] = []

    def things(writer: int, kind: str) -> list[str]:
        return [f"{kind}{writer:02d}n{row:02d}" for row in range(ROWS_EACH)]

    async def read(subject: str, gone: set[str]) -> set[str]:
        """The things of `gone`, each retired before this read began, that a list or a
        walk of `subject` serves."""
        relations, _ = await _taken(lambda: listed(org, NS, subject=subject))
        walk, _ = await _taken(lambda: walked(org, NS, subject, top_k_per_hop=100))
        return gone & ({thing for _, _, thing in relations} | set(walk))

    async def write(writer: int) -> None:
        subject = f"writer{writer:02d}"
        keys = [f"w{writer:02d}/{row:02d}" for row in range(ROWS_EACH)]
        spokes, digests = things(writer, "spoke"), things(writer, "digest")
        # Every other writer's batches go through the suite's server.
        send = server if writer % 2 else here
        batch = {**_scope(org), "agent": f"writer-{writer:02d}"}
        for verb, named in (("files", spokes), ("reads", digests)):
            entries = [
                _entry(key, subject, verb, thing) for key, thing in zip(keys, named, strict=True)
            ]
            body = {**batch, "entries": entries}
            await _taken(partial(send, "memory.bulk_set", body))
            if named is digests:
                retired.update(spokes)  # the revision answered: no row states them
            reads.append(asyncio.create_task(read(subject, set(retired))))
        for row, key in enumerate(keys):
            # One delete of each writer goes through the suite's server.
            delete = server if row == 0 else here
            body = {**batch, "memory_key": key}
            out, refused = await _taken(partial(delete, "memory.delete", body))
            # A delete refused after its tombstone finds no row when it is sent again.
            assert out["tombstoned"] or (refused and not out["found"]), key
            retired.add(digests[row])
            reads.append(asyncio.create_task(read(subject, set(retired))))

    await asyncio.gather(*(write(writer) for writer in range(WRITERS)))
    stale = await asyncio.gather(*reads)
    await after_write.drain()
    assert set().union(*stale) == set()
    assert len(stale) == WRITERS * (2 + ROWS_EACH)  # the writes that answered
    assert len(retired) == 2 * WRITERS * ROWS_EACH

    whole = await here("facts.list", {"org": org, "namespace": NS, "limit": 100})
    assert whole["rows"] == []
    for writer in range(WRITERS):
        assert await _served(org, f"writer{writer:02d}") == set(), writer
