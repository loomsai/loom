"""A walk sees the graph its caller just wrote.

`memory.set` projects its entity edges beside the response. `facts.traverse` remembers a
walk for a minute. Together, a client that wrote and then walked could otherwise be
handed, for a whole minute, the walk read before its edges landed. The walk waits for
its namespace's projections in flight, never serves a walk read before the namespace's
last graph write, reads with sequential consistency inside the replication window after
one, and remembers no walk read inside that window. Both live in one store every process
reads, stamped by that store's clock, so a write on one process retires a walk another
remembered whatever the hosts' clocks say: `loom.graph_projections` under the ClickHouse
authority, and Postgres under the Postgres authority, where a write generation also
retires a walk.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import ch as ch_mod
from server.memory.api.models_facts import FactsTraverseInput, FactsTraverseOutput
from server.memory.app import after_write
from server.memory.app import facts as facts_handler
from server.memory.app import graph_write_marks as gwm
from server.memory.store import graph_projections as gp
from server.settings import settings
from tests.unit.ch_fake import identity_answers_nothing


class _Server:
    """One store of the marks as every process sees it, on its server's clock (`skew_s`
    behind the hosts' clocks: no host clock is ever compared to it). With `counted`, it
    keeps a write generation as Postgres does."""

    def __init__(self, *, counted: bool = False) -> None:
        self.generation: int | None = 0 if counted else None
        self.skew_s = 0.0
        self.busy: dict[str, datetime] = {}
        self.written: datetime | None = None
        self.log: list[str] = []
        self.reads = 0
        self.fail_reads = self.fail_begin = self.fail_end = False
        self.fail_writes = 0
        self.write_delay_s = 0.0
        self._n = 0

    def now(self) -> datetime:
        return datetime.now(UTC) - timedelta(seconds=self.skew_s)

    async def begin(self, org: str, namespace: str, *, stale_s: float, **_: Any) -> str:
        self._n += 1
        token = f"{namespace}/{self._n}"
        if self.fail_begin:
            raise gp.BeginUncertain(token, TimeoutError("begin timed out"))
        self.busy[token] = self.now()
        return token

    async def end(self, org: str, namespace: str, token: str, **_: Any) -> None:
        if self.fail_end:
            raise ConnectionError("end lost")
        self.busy.pop(token, None)
        self.log.append("end")

    async def note_writes(self, keys: list[tuple[str, str]], **_: Any) -> None:
        await asyncio.sleep(self.write_delay_s)
        if self.fail_writes:
            self.fail_writes -= 1
            raise ConnectionError("write lost")
        self.log.append("write")
        self.written = self.now()
        if self.generation is not None:
            self.generation += 1

    async def snapshot(self, org: str, namespace: str, *, stale_s: float, **_: Any) -> gp.Snapshot:
        self.reads += 1
        if self.fail_reads:
            raise ConnectionError("ClickHouse unreachable")
        now = self.now()
        busy = {
            t
            for t, at in self.busy.items()
            if t.startswith(f"{namespace}/") and (now - at).total_seconds() < stale_s
        }
        return gp.Snapshot(
            now=now, busy=frozenset(busy), written=self.written, generation=self.generation
        )

    def another_process(self, *, ns: str = "n", ago_s: float = 0.0) -> str:
        """A projection another process began; returns its token."""
        self._n += 1
        token = f"{ns}/{self._n}"
        self.busy[token] = self.now() - timedelta(seconds=ago_s)
        return token

    def another_process_writes(self) -> None:
        time.sleep(0.002)  # a later millisecond than the walk before it
        self.written = self.now()
        if self.generation is not None:
            self.generation += 1


@pytest.fixture(autouse=True)
def server(monkeypatch: pytest.MonkeyPatch):
    identity_answers_nothing(monkeypatch)
    s = _Server()
    for name in ("begin", "end", "note_writes", "snapshot"):
        monkeypatch.setattr(gp, name, getattr(s, name))
    facts_handler.reset_traverse_cache()
    return s


def _walk_counter(monkeypatch: pytest.MonkeyPatch, server: _Server) -> dict[str, Any]:
    state: dict[str, Any] = {"walks": 0, "sequential": [], "graph": ["alice"], "read_at": []}

    async def fake_walk(inp: FactsTraverseInput) -> FactsTraverseOutput:
        state["walks"] += 1
        state["sequential"].append(ch_mod.sequential_reads_active())
        state["read_at"].append(server.now())
        return FactsTraverseOutput(
            seed=inp.seed_entity, nodes=[], truncated=len(state["graph"]) > 1
        )

    monkeypatch.setattr(facts_handler, "_handle_facts_traverse_uncached", fake_walk)
    return state


def _walk(ns: str = "n") -> FactsTraverseInput:
    return FactsTraverseInput(org="o", namespace=ns, seed_entity="alice", max_hops=2)


@pytest.fixture
def no_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_read_your_writes_window_s", 0.0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_window")
async def test_a_graph_write_retires_the_walk_remembered_before_it(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    state = _walk_counter(monkeypatch, server)
    await facts_handler.handle_facts_traverse(_walk())
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 1  # remembered

    gwm.note_write("o", "n")  # not recorded yet: this process counts it at once
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 2
    assert await gwm.flush_now() and server.log == ["write"]
    await asyncio.sleep(0.002)
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 3  # read before the recorded write: not served
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 3  # read after it: remembered again


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_window")
async def test_another_processs_write_retires_the_memo_whatever_this_hosts_clock_says(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    """The memo's stamp is the server's clock, read before the walk is: a server
    clock a minute behind this host still retires the walk."""
    server.skew_s = 60.0
    state = _walk_counter(monkeypatch, server)
    await facts_handler.handle_facts_traverse(_walk())
    kept = facts_handler._walks.get(facts_handler._traverse_key(_walk()))
    assert kept is not None
    stamp = kept.started
    assert stamp <= state["read_at"][0]  # stamped before the graph was read
    server.another_process_writes()
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 2


@pytest.mark.asyncio
async def test_inside_the_window_a_walk_reads_sequentially_and_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_read_your_writes_window_s", 20.0)
    monkeypatch.setattr(settings, "ch_read_your_writes", True)
    state = _walk_counter(monkeypatch, server)
    server.another_process_writes()
    await facts_handler.handle_facts_traverse(_walk())
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 2 and state["sequential"] == [True, True]

    server.written = server.now() - timedelta(seconds=60)  # outside the window
    await facts_handler.handle_facts_traverse(_walk())
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 3 and state["sequential"][-1] is False


@pytest.mark.asyncio
async def test_inside_the_window_a_path_reads_sequentially_over_pairs_and_typed(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    # Fails when a path inside the replication window after its namespace's last graph
    # write reads a replica that may not hold the write, or when only a path over pairs
    # reads with sequential consistency there.
    from server.memory.api.models_facts import FactsPathInput, FactsPathOutput

    monkeypatch.setattr(settings, "ch_read_your_writes_window_s", 20.0)
    monkeypatch.setattr(settings, "ch_read_your_writes", True)
    sequential: list[bool] = []

    async def search(
        inp: FactsPathInput, a: list[str], b: list[str], _identity: object
    ) -> FactsPathOutput:
        sequential.append(ch_mod.sequential_reads_active())
        return FactsPathOutput(
            entity_a=a[0], entity_b=b[0], found=False, path=[], edges=[], hops=0, truncated=False
        )

    monkeypatch.setattr(facts_handler, "_path_search", search)
    over_pairs = FactsPathInput(org="o", namespace="n", entity_a="alice", entity_b="bob")
    typed = over_pairs.model_copy(update={"labeled": True})
    server.another_process_writes()
    await facts_handler.handle_facts_path(over_pairs)
    await facts_handler.handle_facts_path(typed)
    assert sequential == [True, True]

    server.written = server.now() - timedelta(seconds=60)  # outside the window
    await facts_handler.handle_facts_path(over_pairs)
    await facts_handler.handle_facts_path(typed)
    assert sequential[2:] == [False, False]


@pytest.mark.asyncio
async def test_a_walk_waits_for_its_namespaces_projection_in_this_process(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    state = _walk_counter(monkeypatch, server)

    async def projection() -> None:
        await asyncio.sleep(0.05)
        state["graph"].append("bob")

    after_write.schedule(projection(), name="t-projection", scope=("o", "n"))
    out = await facts_handler.handle_facts_traverse(_walk())
    assert out.truncated is True


@pytest.mark.asyncio
async def test_a_projection_is_in_flight_from_before_the_write_answers_until_it_ends(
    server: _Server,
) -> None:
    """Recorded before `track` returns (the write answers after it); at its end the
    namespace's write is recorded and then the projection is cleared."""
    landed = asyncio.Event()

    async def projection() -> None:
        await landed.wait()

    task = after_write.schedule(projection(), name="t-projection", scope=("o", "n"))
    await gwm.track("o", "n", task)
    assert len(server.busy) == 1
    landed.set()
    await task
    await gwm.drain(timeout_s=2.0)
    assert server.busy == {} and server.log == ["write", "end"]


@pytest.mark.asyncio
async def test_a_projections_own_inserts_are_recorded_once_by_its_end(server: _Server) -> None:
    async def projection() -> None:
        gwm.observe_insert("loom.entity_edges", [{"org": "o", "namespace": "n"}])
        await asyncio.sleep(0.1)  # past the flush delay

    task = after_write.schedule(projection(), name="t-projection", scope=("o", "n"))
    await gwm.track("o", "n", task)
    await task
    await gwm.drain(timeout_s=2.0)
    assert server.log == ["write", "end"]
    gwm.observe_insert("loom.entity_edges", [{"org": "o", "namespace": "n"}])
    await gwm.drain(timeout_s=2.0)
    assert server.log == ["write", "end", "write"], "a write after the projection is recorded"


@pytest.mark.asyncio
async def test_a_walk_that_sees_a_projection_ended_sees_its_write(server: _Server) -> None:
    server.write_delay_s = 0.05
    await gwm.track("o", "n", None)
    await asyncio.sleep(0.02)
    assert server.busy and server.log == []  # not cleared before its write lands
    await gwm.drain(timeout_s=2.0)
    marks = await gwm.last_write("o", "n", wait_s=0.0)
    assert not server.busy and marks.written is not None and marks.written <= marks.started


@pytest.mark.asyncio
async def test_an_end_whose_write_fails_leaves_its_projection_in_flight(
    server: _Server, caplog: pytest.LogCaptureFixture
) -> None:
    server.fail_writes = 1
    await gwm.track("o", "n", None)
    await gwm.drain(timeout_s=2.0)
    assert len(server.busy) == 1 and "end" not in server.log
    assert "graph projection end not written" in caplog.text
    await asyncio.sleep(0.1)
    assert server.log == ["write"], "the flush records the write the end lost"


@pytest.mark.asyncio
async def test_an_uncertain_begin_is_still_ended_and_a_failed_end_is_logged(
    server: _Server, caplog: pytest.LogCaptureFixture
) -> None:
    server.fail_begin = True
    await gwm.track("o", "n", None)  # never raises
    assert server.log == [], "no second Keeper write before the answer"
    await gwm.drain(timeout_s=2.0)
    assert server.log == ["write", "end"]

    server.fail_begin, server.fail_end = False, True
    await gwm.track("o", "n", None)
    await gwm.drain(timeout_s=2.0)
    assert "graph projection end not written" in caplog.text
    assert all(t.done() and t.exception() is None for t in gwm._ends)


@pytest.mark.asyncio
async def test_a_begin_that_recorded_nothing_still_notes_the_write(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(gp, "begin", nothing)  # every slot held: no walk elsewhere waits on it
    await gwm.track("o", "n", None)
    assert server.log == ["write"], "a write before the answer"
    await gwm.drain(timeout_s=2.0)
    assert server.log == ["write", "write"], "and again at its end"


@pytest.mark.asyncio
async def test_a_walk_does_not_wait_on_projections_that_began_after_it(server: _Server) -> None:
    """Under steady writes every walk would otherwise wait its whole bound."""
    earlier = server.another_process()

    async def steady_writes() -> None:
        for _ in range(20):
            await asyncio.sleep(0.02)
            server.another_process()  # began after the walk, never ended

    async def earlier_lands() -> None:
        await asyncio.sleep(0.15)
        del server.busy[earlier]

    writers = asyncio.gather(steady_writes(), earlier_lands())
    t0 = time.monotonic()
    await gwm.last_write("o", "n", wait_s=2.0)
    took = time.monotonic() - t0
    await writers
    assert 0.15 <= took < 0.6
    assert server.reads <= 4  # one read, then one per poll


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_window")
async def test_a_projection_still_in_flight_after_the_wait_retires_the_memo(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    monkeypatch.setattr(settings, "memory_facts_projection_wait_s", 0.15)
    state = _walk_counter(monkeypatch, server)
    await facts_handler.handle_facts_traverse(_walk())
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 1
    server.another_process()  # its edges are still landing when the wait ends
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 2  # never served from a memo read before it lands


@pytest.mark.asyncio
async def test_a_projection_waited_out_once_is_not_waited_on_again(server: _Server) -> None:
    """A process killed mid-projection leaves its record for STALE_PENDING_S: one
    walk waits it out, the next walks of this process do not."""
    server.another_process()
    t0 = time.monotonic()
    marks = await gwm.last_write("o", "n", wait_s=0.2)
    assert time.monotonic() - t0 >= 0.2 and marks.write_now  # counted as a write now
    t0 = time.monotonic()
    marks = await gwm.last_write("o", "n", wait_s=0.2)
    assert time.monotonic() - t0 < 0.1
    assert marks.write_now, "still a write while it is recorded"


@pytest.mark.asyncio
async def test_the_erasure_wait_waits_on_a_projection_a_walk_gave_up_on(server: _Server) -> None:
    """The user erasure's prune waits on every projection in flight, even one a walk of
    this process waited out, and reads nothing once its time is spent."""
    token = server.another_process()
    await gwm.last_write("o", "n", wait_s=0.1)  # the walk gives up on it

    async def it_ends() -> None:
        await asyncio.sleep(0.15)
        del server.busy[token]

    ending = asyncio.create_task(it_ends())
    t0 = time.monotonic()
    await gwm.wait_projections("o", "n", wait_s=2.0)
    await ending
    assert 0.1 <= time.monotonic() - t0 < 1.0
    reads = server.reads
    server.another_process()
    await gwm.wait_projections("o", "n", wait_s=0)
    assert server.reads == reads


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_window")
async def test_no_walk_is_remembered_while_a_waited_out_projection_is_recorded(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    monkeypatch.setattr(settings, "memory_facts_projection_wait_s", 0.1)
    state = _walk_counter(monkeypatch, server)
    server.another_process()  # its process died mid-projection
    for _ in range(3):
        await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 3


@pytest.mark.asyncio
async def test_overlapping_projections_keep_the_namespace_busy_until_both_end(
    server: _Server,
) -> None:
    slow = server.another_process()
    quick = server.another_process()
    del server.busy[quick]
    t0 = time.monotonic()
    await gwm.last_write("o", "n", wait_s=0.2)
    assert time.monotonic() - t0 >= 0.2  # still waited on the slow one
    gwm._reset_for_tests()
    del server.busy[slow]
    t0 = time.monotonic()
    await gwm.last_write("o", "n", wait_s=2.0)
    assert time.monotonic() - t0 < 0.1


@pytest.mark.asyncio
async def test_a_walk_waits_for_another_processs_projection_in_flight(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    state = _walk_counter(monkeypatch, server)
    token = server.another_process()

    async def its_projection_lands() -> None:
        await asyncio.sleep(0.15)
        state["graph"].append("bob")
        server.another_process_writes()
        del server.busy[token]

    landing = asyncio.create_task(its_projection_lands())
    out = await facts_handler.handle_facts_traverse(_walk())
    await landing
    assert out.truncated is True


@pytest.mark.asyncio
async def test_the_wait_for_another_processs_projection_is_bounded(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    state = _walk_counter(monkeypatch, server)
    monkeypatch.setattr(settings, "memory_facts_projection_wait_s", 0.3)
    server.another_process()  # never ends
    t0 = time.monotonic()
    await facts_handler.handle_facts_traverse(_walk())
    assert 0.25 <= time.monotonic() - t0 < 1.5 and state["walks"] == 1


@pytest.mark.asyncio
async def test_unreadable_marks_walk_uncached_and_never_fail(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    state = _walk_counter(monkeypatch, server)
    server.fail_reads = True
    await facts_handler.handle_facts_traverse(_walk())
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 2 and len(facts_handler._walks) == 0


@pytest.mark.asyncio
@pytest.mark.relink_cursor
async def test_an_unread_relink_cursor_fails_the_walk_and_the_path_and_remembers_nothing(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    # Fails when a cursor read that failed answers as before the relink sweep: a swept
    # namespace would follow every open pair, deleted rows' pairs included, and the
    # walk would be remembered.
    from server.memory.api.models_facts import FactsPathInput
    from server.memory.app import graph_support
    from server.workers import status_store

    reads: list[str] = []

    async def unread(worker: str, **_: Any) -> str:
        reads.append(worker)
        raise ConnectionError("cursor unread")

    class _NoStatement:
        async def query_all(self, *_: Any, **__: Any) -> list[Any]:
            raise AssertionError("the graph was read")

    monkeypatch.setattr(status_store, "read_resume_cursors", unread)
    monkeypatch.setattr(facts_handler, "get_client", _NoStatement)
    path = FactsPathInput(org="o", namespace="n", entity_a="alice", entity_b="bob")
    for _ in range(2):  # the second call reads the cursor again
        with pytest.raises(ConnectionError, match="cursor unread"):
            await facts_handler.handle_facts_traverse(_walk())
        with pytest.raises(ConnectionError, match="cursor unread"):
            await facts_handler.handle_facts_path(path)
    assert len(reads) == 4 and len(facts_handler._walks) == 0
    assert not graph_support._seen.passed("o", "n")


# ---- recording the writes ------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_flush_at_a_time_and_writes_meanwhile_go_with_the_next(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.write_delay_s = 0.1
    calls: list[list[tuple[str, str]]] = []
    real = server.note_writes

    async def note_writes(keys: list[tuple[str, str]], **kw: Any) -> None:
        calls.append(list(keys))
        await real(keys, **kw)

    monkeypatch.setattr(gp, "note_writes", note_writes)
    gwm.note_write("o", "a")
    await asyncio.sleep(0.05)  # its flush is in flight
    gwm.note_write("o", "b")
    gwm.note_write("o", "c")
    await asyncio.sleep(0.3)
    assert calls == [[("o", "a")], [("o", "b"), ("o", "c")]]
    assert gwm._unrecorded == set()


@pytest.mark.asyncio
async def test_a_failed_flush_is_retried(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gwm, "_RETRY_S", 0.05)
    server.fail_writes = 1
    gwm.note_write("o", "n")
    await asyncio.sleep(0.2)
    assert server.log == ["write"] and gwm._unrecorded == set()


@pytest.mark.asyncio
async def test_the_shutdown_drain_records_the_writes_and_lands_a_pending_end(
    server: _Server,
) -> None:
    server.write_delay_s = 0.1
    await gwm.track("o", "n", None)
    gwm.note_write("o", "other")
    assert server.log == []
    assert await gwm.drain(timeout_s=2.0) >= 1
    assert server.log.count("write") == 2 and "end" in server.log


@pytest.mark.asyncio
async def test_settle_is_bounded() -> None:
    async def stuck() -> None:
        await asyncio.sleep(5)

    task = after_write.schedule(stuck(), name="t-stuck", scope=("o", "n"))
    assert task is not None
    try:
        assert await asyncio.wait_for(after_write.settle("o", "n", timeout_s=0.05), 1.0) == 1
    finally:
        task.cancel()


def test_namespaces_of_rows_reads_graph_tables_only() -> None:
    rows = [{"org": "o", "namespace": "n", "src": "a", "dst": "b"}]
    assert gwm.namespaces_of_rows("loom.entity_edges", rows) == {("o", "n")}
    assert gwm.namespaces_of_rows("loom.entity_triples", rows) == {("o", "n")}
    assert gwm.namespaces_of_rows("loom.memory", rows) == set()


@pytest.mark.asyncio
async def test_edges_wait_for_their_flush_unless_told_not_to() -> None:
    """A graph write mark follows the rows it answers for: `bulk_set` (the default)
    waits as the projection beside a `memory.set` does."""
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
    from server.memory.app.projections import write_entity_edges

    class _CH:
        def __init__(self) -> None:
            self.inserts: list[tuple[str, dict[str, Any]]] = []

        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            return []

        async def insert(self, table: str, rows: list[dict[str, Any]], settings=None):
            self.inserts.append((table, dict(settings or {})))

    inp = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="t",
        entries=[
            _BulkSetEntry(
                memory_key="m", value="Bob works on Project X", entities=["bob", "project x"]
            )
        ],
    )
    for kw, want in (({}, 1), ({"wait_visible": False}, 0)):
        ch = _CH()
        await write_entity_edges(inp, [_BulkSetResult(memory_key="m", version=0)], ch=ch, **kw)
        tables = {t for t, _ in ch.inserts}
        assert {"loom.entity_edges", "loom.entity_edge_memories"} <= tables
        assert all(s["wait_for_async_insert"] == want for _, s in ch.inserts)


@pytest.mark.asyncio
async def test_a_projections_end_is_attributed_in_the_query_log(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end runs detached, in no request's context: it tags its own statements."""
    tags: list[str] = []

    async def _end(*_: Any, **__: Any) -> None:
        tags.append(ch_mod.current_query_tag())

    monkeypatch.setattr(gp, "end", _end)
    await gwm.track("o", "n", None)
    await gwm.drain(timeout_s=2.0)
    assert tags == [gwm.END_QUERY_TAG]


def test_a_path_waits_for_the_projections_in_flight_like_a_walk(monkeypatch) -> None:
    from server.memory.api.models_facts import FactsPathInput
    from server.memory.app import facts

    calls: list[str] = []

    async def wait(org: str, ns: str):
        calls.append(f"wait {org}/{ns}")
        raise RuntimeError("marks unreadable")  # the path still walks

    def walk():
        calls.append("walk")
        raise RuntimeError("stop at the walk")

    monkeypatch.setattr(facts, "_after_own_projections", wait)
    monkeypatch.setattr(facts, "get_client", walk)
    path = FactsPathInput(org="o", namespace="n", entity_a="a", entity_b="b")
    with pytest.raises(RuntimeError, match="stop at the walk"):
        asyncio.run(facts.handle_facts_path(path))
    assert calls == ["wait o/n", "walk"]


_LIVE_ROW: dict[str, Any] = {
    "org": "o",
    "namespace": "n",
    "status": "active",
    "tombstoned_at": None,
    "expires_at": None,
    "valid_to": None,
}


@pytest.mark.asyncio
async def test_a_memory_insert_records_a_graph_write_only_for_a_row_that_holds_no_edge(
    server: _Server,
) -> None:
    # Fails when every memory write retires its namespace's remembered walks, or when a
    # row that stopped holding its pairs leaves them in place.
    soon, gone = (datetime.now(UTC).replace(tzinfo=None) + timedelta(days=d) for d in (1, -1))
    for holder in (_LIVE_ROW, {**_LIVE_ROW, "status": "duplicate", "expires_at": soon}):
        gwm.observe_insert("loom.memory", [holder])
        await gwm.drain(timeout_s=2.0)
    assert server.log == []

    retired = (
        {"tombstoned_at": gone},
        {"status": "superseded"},
        {"status": "rejected"},
        {"status": "proposed"},
        {"expires_at": gone},
        {"valid_to": gone},
    )
    for change in retired:
        gwm.observe_insert("loom.memory", [_LIVE_ROW, {**_LIVE_ROW, **change}])
        await gwm.drain(timeout_s=2.0)
    assert server.log == ["write"] * len(retired)


@pytest.mark.asyncio
async def test_a_write_that_changes_what_live_rows_hold_records_one_graph_write_a_namespace(
    server: _Server,
) -> None:
    # Fails when a revision, a restore or a rollback (rows that are live after the
    # write, which the insert observer passes over) leaves the remembered walks.
    gwm.note_rows([_LIVE_ROW, _LIVE_ROW, {**_LIVE_ROW, "namespace": "m"}])
    assert gwm._unrecorded == {("o", "n"), ("o", "m")}
    await gwm.drain(timeout_s=2.0)
    assert server.log == ["write"]
    gwm.note_rows([{"org": "", "namespace": "n"}, {"org": "o"}])  # no scope, no write
    assert gwm._unrecorded == set()


@pytest.mark.asyncio
async def test_a_revision_records_a_graph_write_for_another_value_or_a_row_that_held_no_edge(
    server: _Server,
) -> None:
    # Fails when a live row written with the value it had over an expired, ended or
    # retired version leaves the walks remembered while it held no edge, or when a
    # restatement of a live row's value retires them.
    from types import SimpleNamespace

    gone = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
    live = {"status": "active", "tombstoned_at": None, "expires_at": None, "valid_to": None}
    gwm.note_revision(SimpleNamespace(**live, content_sha256="a"), _LIVE_ROW, "a")
    assert gwm._unrecorded == set()

    cases = (
        ({}, "b"),
        ({"expires_at": gone}, "a"),
        ({"valid_to": gone}, "a"),
        ({"status": "superseded"}, "a"),
        ({"status": "rejected"}, "a"),
    )
    for change, sha in cases:
        previous = SimpleNamespace(**{**live, **change}, content_sha256="a")
        gwm.note_revision(previous, _LIVE_ROW, sha)
        await gwm.drain(timeout_s=2.0)
    assert server.log == ["write"] * len(cases)


@pytest.mark.asyncio
async def test_a_touch_records_a_graph_write_only_over_a_head_that_held_no_edge(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    # Fails when a touch that makes an expired row live again leaves the walks
    # remembered while the row held no pair (the new row holds its pairs, so the insert
    # observer passes over it, and a touch writes no edge), when a touch of a live row
    # retires them, or when the write is recorded only by a call that returns.
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app import handlers
    from server.memory.store.rows import identity_key
    from tests.unit.test_memory_touch_expiry import _CH, _row

    gone = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
    heads = {
        "live": _row("live", entities=["alice", "cara"], content_sha256="b" * 64),
        "lapsed": _row(
            "lapsed", entities=["alice", "bob"], content_sha256="a" * 64, expires_at=gone
        ),
    }
    ch = _CH()
    ch.heads = {identity_key(head): head for head in heads.values()}

    async def head_of(ident: Any, key: str, **_: Any) -> Any:
        return heads.get(key)

    async def heads_of(ident: Any, keys: list[str], **_: Any) -> list[Any]:
        return [heads[key] for key in keys if key in heads]

    async def no_vector(items: list[Any], **_: Any) -> int:
        return 0

    monkeypatch.setattr(handlers, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.store.get_by_key", head_of)
    monkeypatch.setattr("server.memory.store.get_many_by_keys", heads_of)
    monkeypatch.setattr("server.memory.store.reemit_embedding_rows_for_keys", no_vector)

    async def touched(*keys: str) -> set[tuple[str, str]]:
        """The namespaces a touch of `keys` left a graph write for."""
        head = heads[keys[0]]
        target = {"memory_key": keys[0]} if len(keys) == 1 else {"memory_keys": list(keys)}
        try:
            out = await handlers.handle_memory_touch(
                MemoryTouchInput(
                    org=head.org,
                    namespace=head.namespace,
                    agent=head.agent,
                    ttl_seconds=3600,
                    **target,
                )
            )
            assert out.touched
        finally:
            assert [row["memory_key"] for row in ch.inserts[-1][1]] == list(keys)
            noted = set(gwm._unrecorded)
            await gwm.drain(timeout_s=2.0)
        return noted

    assert await touched("live") == set() and server.log == []
    assert await touched("lapsed") == {("test", "personal")} and server.log == ["write"]
    # Many keys of one namespace: one write.
    assert await touched("live", "lapsed") == {("test", "personal")}
    assert server.log == ["write", "write"]

    # A touch that raises once its rows are in (a holder cleanup that is cancelled, a
    # publication that fails) has recorded the write.
    insert = memory_repo.insert_versions_over_heads

    async def raises_once_its_rows_are_in(rows: Any, read: Any, **kw: Any) -> int:
        await insert(rows, read, **kw)
        raise ConnectionError("publication failed")

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", raises_once_its_rows_are_in)
    with pytest.raises(ConnectionError, match="publication failed"):
        await touched("lapsed")
    assert server.log == ["write", "write", "write"]


# ---- Postgres alone, under the Postgres authority -------------------------------------


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch, server: _Server) -> _Server:
    """The marks as Postgres keeps them: with a write generation."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    server.generation = 0
    return server


def _kept() -> Any:
    """The walk `_walk()` remembered, or None."""
    return facts_handler._walks.get(facts_handler._traverse_key(_walk()))


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_window")
async def test_a_new_generation_retires_the_memo_whatever_the_stamp_says(
    monkeypatch: pytest.MonkeyPatch, counted: _Server
) -> None:
    """A write stamped before the walk's start (a clock moved back) still retires it."""
    state = _walk_counter(monkeypatch, counted)
    await facts_handler.handle_facts_traverse(_walk())
    started = _kept().started
    counted.another_process_writes()
    counted.written = started - timedelta(seconds=60)
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_window")
async def test_an_unchanged_generation_and_stamp_serve_the_memo(
    monkeypatch: pytest.MonkeyPatch, counted: _Server
) -> None:
    state = _walk_counter(monkeypatch, counted)
    await facts_handler.handle_facts_traverse(_walk())
    await facts_handler.handle_facts_traverse(_walk())
    assert state["walks"] == 1 and counted.generation == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_window")
async def test_an_unrecorded_write_of_this_process_neither_serves_nor_keeps_a_walk(
    monkeypatch: pytest.MonkeyPatch, counted: _Server
) -> None:
    """Inside `_FLUSH_S`, and for as long as Postgres keeps refusing the write."""
    monkeypatch.setattr(gwm, "_RETRY_S", 0.05)
    state = _walk_counter(monkeypatch, counted)
    await facts_handler.handle_facts_traverse(_walk())
    kept = _kept()
    counted.fail_writes = 1000
    gwm.note_write("o", "n")
    for _ in range(3):
        await facts_handler.handle_facts_traverse(_walk())
        await asyncio.sleep(0.06)  # flushes run and fail
    assert state["walks"] == 4 and _kept() is kept
    marks = await gwm.last_write("o", "n", wait_s=0.0)
    assert marks.write_now and marks.generation == 0
    counted.fail_writes = 0
    await asyncio.sleep(0.1)
    assert not (await gwm.last_write("o", "n", wait_s=0.0)).write_now


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_window")
async def test_a_busy_or_waited_out_projection_neither_serves_nor_keeps_a_walk(
    monkeypatch: pytest.MonkeyPatch, counted: _Server
) -> None:
    monkeypatch.setattr(settings, "memory_facts_projection_wait_s", 0.1)
    state = _walk_counter(monkeypatch, counted)
    await facts_handler.handle_facts_traverse(_walk())
    kept = _kept()
    counted.another_process()  # never ends; no stamp or generation moves
    await facts_handler.handle_facts_traverse(_walk())  # busy after the wait
    await facts_handler.handle_facts_traverse(_walk())  # waited out before
    assert state["walks"] == 3 and _kept() is kept


@pytest.mark.asyncio
async def test_last_write_sets_write_now_only_for_its_three_cases(counted: _Server) -> None:
    assert not (await gwm.last_write("o", "n", wait_s=0.0)).write_now
    counted.another_process_writes()
    assert not (await gwm.last_write("o", "n", wait_s=0.0)).write_now  # a recorded write
    gwm.note_write("o", "n")
    assert (await gwm.last_write("o", "n", wait_s=0.0)).write_now  # unrecorded, own
    assert await gwm.flush_now()
    assert not (await gwm.last_write("o", "n", wait_s=0.0)).write_now
    counted.another_process()
    assert (await gwm.last_write("o", "n", wait_s=0.05)).write_now  # busy after the wait
    t0 = time.monotonic()
    assert (await gwm.last_write("o", "n", wait_s=0.5)).write_now  # waited out before
    assert time.monotonic() - t0 < 0.1


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(("window_s", "sequential"), [(0.0, False), (20.0, True)])
async def test_a_write_now_walk_reads_sequentially_only_inside_the_window_and_is_not_kept(
    monkeypatch: pytest.MonkeyPatch,
    server: _Server,
    authority: str,
    window_s: float,
    sequential: bool,
) -> None:
    # Fails when a write that counts at the walk makes it sequential with the window
    # turned off (0), or when such a walk is remembered.
    monkeypatch.setattr(settings, "storage_authority", authority)
    monkeypatch.setattr(settings, "ch_read_your_writes_window_s", window_s)
    monkeypatch.setattr(settings, "ch_read_your_writes", True)
    state = _walk_counter(monkeypatch, server)
    server.fail_writes = 1000  # the write stays this process's own, unrecorded
    gwm.note_write("o", "n")
    await facts_handler.handle_facts_traverse(_walk())
    assert state["sequential"] == [sequential] and _kept() is None


@pytest.mark.asyncio
async def test_settling_reads_the_write_against_the_stores_own_clock(
    monkeypatch: pytest.MonkeyPatch, counted: _Server
) -> None:
    """Postgres's clock a minute behind the hosts': its write of just now settles."""
    monkeypatch.setattr(settings, "ch_read_your_writes_window_s", 20.0)
    monkeypatch.setattr(settings, "ch_read_your_writes", True)
    state = _walk_counter(monkeypatch, counted)
    counted.skew_s = 60.0
    counted.written = counted.now()
    await facts_handler.handle_facts_traverse(_walk())
    assert state["sequential"] == [True] and _kept() is None
    counted.written = counted.now() - timedelta(seconds=30)
    await facts_handler.handle_facts_traverse(_walk())
    assert state["sequential"][-1] is False and _kept() is not None


@pytest.mark.asyncio
async def test_an_uncertain_postgres_begin_counts_as_a_write_and_is_still_ended(
    counted: _Server,
) -> None:
    # Fails when the begin's row may be missing and nothing else marks the projection:
    # under the ClickHouse authority it is only ended (the test above).
    counted.fail_begin = True
    await gwm.track("o", "n", None)
    assert counted.log == ["write"], "before the answer"
    await gwm.drain(timeout_s=2.0)
    assert counted.log == ["write", "write", "end"] and counted.generation == 2
