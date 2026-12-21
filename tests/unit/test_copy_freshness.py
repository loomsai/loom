"""Which copies of assigned sources a read leaves out (`server/knowledge/app/copy_freshness.py`):
the stamp read and its cache, the comparison with the bound, the unread case, and the
WHERE term every statement over documents and chunks takes.

A defect these fail on: a namespace read on every request, or two reads for two
requests that miss it together; a bound captured at the read; a stamp at the bound
withheld; a source never verified judged by anything but its creation; a failed read
that serves copies or is kept; a reserved name read; a cache that grows past its bound;
a clause with the prefix written as a literal, or one that hides a source id in another
namespace; a chunk statement that takes its scope without the check; the copies a switch
left served while its retirement waits; and a read after this process's own change that
is not sequential.
"""

from __future__ import annotations

import ast
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.core.ch import sequential_reads_active
from server.knowledge.app import copy_freshness, namespace_reads
from server.knowledge.domain import assigned_source
from server.knowledge.store import documents as documents_repo
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.copy_stamps

ORG = "acme"
NOW = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
WITHHOLD, MAX_AGE = 129_600, 604_800
ONE = "11111111-1111-4111-8111-111111111111"
TWO = "22222222-2222-4222-8222-222222222222"
REGISTRY, STATES = "FROM loom.knowledge_sources", "FROM loom.code_index_state"
APP = Path(__file__).resolve().parents[2] / "server" / "knowledge" / "app"


def _source(namespace: str, name: str, source_id: str, created: timedelta) -> dict[str, Any]:
    """A registry row as the stamp read returns it, created `created` ago."""
    created_at = (NOW - created).replace(tzinfo=None)
    return {"namespace": namespace, "name": name, "source_id": source_id, "created_at": created_at}


def _state(namespace: str, name: str, verified: timedelta | None, **more: Any) -> dict[str, Any]:
    """A sync state whose last turn with no error ended `verified` ago."""
    detail = dict(more)
    if verified is not None:
        detail["verified_at"] = (NOW - verified).replace(microsecond=0).isoformat()
    return {
        "namespace": namespace,
        "state_key": f"knowledge_source:{name}",
        "state_value": "",
        "detail": json.dumps(detail),
    }


def _store(sources: list[dict[str, Any]], states: list[dict[str, Any]]) -> RecordingCH:
    """A store that answers the two statements of the stamp read from `sources` and
    `states`, as lists the test may change between reads."""

    def registry(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = [row for row in sources if row["namespace"] in params["names"]]
        return rows[: params["limit"]]

    def state(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        keys = {tuple(key) for key in params["keys"]}
        return [row for row in states if (row["namespace"], row["state_key"]) in keys]

    return RecordingCH().on(REGISTRY, registry).on(STATES, state)


@pytest.fixture(autouse=True)
def switched(monkeypatch: pytest.MonkeyPatch) -> set[tuple[str, str]]:
    """The (namespace, source id) pairs whose switch to `mirrored` still waits for its
    retirement there, as `switched_in` answers them: none unless a test adds one."""
    found: set[tuple[str, str]] = set()

    async def switched_in(org: str, namespaces: list[str], **_: Any) -> set[tuple[str, str]]:
        return {pair for pair in found if pair[0] in namespaces}

    monkeypatch.setattr(copy_freshness.retirements, "switched_in", switched_in)
    return found


def _reads(ch: RecordingCH) -> tuple[int, int]:
    return len(ch.statements(REGISTRY)), len(ch.statements(STATES))


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(namespace_reads.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(copy_freshness, "utc_now", lambda: NOW)
    held = copy_freshness.settings
    monkeypatch.setattr(held, "knowledge_source_worker_copy_withhold_seconds", WITHHOLD)
    monkeypatch.setattr(held, "knowledge_source_worker_copy_max_age_seconds", MAX_AGE)
    degradations.begin()
    return clock


async def test_a_namespace_reads_its_stamps_once_per_cache_life(clock: ManualClock) -> None:
    """Fails when a second request inside the cache's life reads the store, when one
    after it does not, or when a namespace with no source reads a state."""
    ch = _store(
        [_source("docs", "notes", ONE, timedelta(days=30))],
        [_state("docs", "notes", timedelta(hours=1))],
    )

    first = await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    clock.advance(copy_freshness.STAMP_CACHE_SECONDS - 0.5)
    assert await copy_freshness.stamps(ORG, ["docs"], ch=ch) == first
    assert _reads(ch) == (1, 1)
    assert first == {"docs": (copy_freshness.SourceStamp(ONE, NOW - timedelta(hours=1)),)}

    clock.advance(0.5)  # the cache's life has run out: a stamp is kept strictly less
    await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    assert _reads(ch) == (2, 2)

    assert await copy_freshness.stamps(ORG, ["empty"], ch=ch) == {"empty": ()}
    await copy_freshness.stamps(ORG, ["empty"], ch=ch)
    assert _reads(ch) == (3, 2)
    statement = ch.statements(REGISTRY)[0]
    assert statement.params == {
        "org": ORG,
        "names": ["docs"],
        "limit": copy_freshness.STAMP_READ_ROWS + 1,
    }


async def test_namespaces_that_miss_together_are_read_in_one_statement() -> None:
    """Fails when a request over several namespaces reads each alone."""
    ch = _store(
        [
            _source("a", "notes", ONE, timedelta(days=30)),
            _source("b", "notes", TWO, timedelta(days=30)),
        ],
        [_state("a", "notes", timedelta(hours=1)), _state("b", "notes", timedelta(days=3))],
    )
    found = await copy_freshness.withheld(ORG, ["b", "a", "c"], ch=ch)
    assert _reads(ch) == (1, 1)
    assert ch.statements(REGISTRY)[0].params["names"] == ["a", "b", "c"]
    assert found == copy_freshness.Withheld(pairs=frozenset({("b", TWO)}))


class _Gated(RecordingCH):
    """A store whose reads wait until the test opens the gate."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def query_all(self, sql: str, params: Any = None, **more: Any) -> Any:
        await self.gate.wait()
        return await super().query_all(sql, params, **more)


async def _waiting(tasks: list[asyncio.Task[Any]], ch: RecordingCH) -> None:
    """Run until every task waits on the gated read: none is done and none can move."""
    for _ in range(5):
        await asyncio.sleep(0)
    assert not any(task.done() for task in tasks) and not ch.calls


async def test_concurrent_misses_of_one_namespace_share_one_read() -> None:
    """Fails when two requests that miss a namespace at the same moment each read the
    store, or when a request that is cancelled takes the read from the other."""
    ch = _Gated()
    ch.on(REGISTRY, [_source("docs", "notes", ONE, timedelta(days=30))])
    ch.on(STATES, [_state("docs", "notes", timedelta(hours=1))])
    tasks = [asyncio.create_task(copy_freshness.stamps(ORG, ["docs"], ch=ch)) for _ in range(3)]
    await _waiting(tasks, ch)

    tasks[0].cancel()
    ch.gate.set()
    done = await asyncio.gather(*tasks, return_exceptions=True)

    assert isinstance(done[0], asyncio.CancelledError)
    assert (
        done[1] == done[2] == {"docs": (copy_freshness.SourceStamp(ONE, NOW - timedelta(hours=1)),)}
    )
    assert _reads(ch) == (1, 1)


async def test_a_namespace_forgotten_during_its_read_keeps_nothing_of_it() -> None:
    """Fails when a read that began before a turn's commit is kept after it: the
    commit's stamp would wait out the cache on the process that took it."""
    ch = _Gated()
    ch.on(REGISTRY, [_source("docs", "notes", ONE, timedelta(days=30))])
    ch.on(STATES, [_state("docs", "notes", timedelta(days=3))])
    early = asyncio.create_task(copy_freshness.stamps(ORG, ["docs"], ch=ch))
    await _waiting([early], ch)

    copy_freshness.forget(ORG, "docs")
    ch.gate.set()
    await early
    await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    assert _reads(ch) == (2, 2)


async def test_the_bound_is_compared_on_every_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the bound a request applies is the one of the read: a bound lowered
    live withholds on the next request, with no statement."""
    ch = _store(
        [_source("docs", "notes", ONE, timedelta(days=30))],
        [_state("docs", "notes", timedelta(hours=5))],
    )
    assert not (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).pairs

    held = copy_freshness.settings
    monkeypatch.setattr(held, "knowledge_source_worker_copy_withhold_seconds", 3600)
    assert (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).pairs == {("docs", ONE)}
    assert _reads(ch) == (1, 1)

    # The smaller of the two bounds applies, whichever setting holds it.
    monkeypatch.setattr(held, "knowledge_source_worker_copy_withhold_seconds", 10 * MAX_AGE)
    assert copy_freshness.bound_seconds() == MAX_AGE
    monkeypatch.setattr(held, "knowledge_source_worker_copy_max_age_seconds", 7200)
    assert copy_freshness.bound_seconds() == 7200
    assert (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).pairs == {("docs", ONE)}
    assert _reads(ch) == (1, 1)


async def test_a_stamp_exactly_at_the_bound_is_served() -> None:
    """Fails when a source verified exactly the bound ago is withheld, or one verified a
    second earlier is served."""
    ch = _store(
        [
            _source("docs", "at", ONE, timedelta(days=30)),
            _source("docs", "past", TWO, timedelta(days=30)),
        ],
        [
            _state("docs", "at", timedelta(seconds=WITHHOLD)),
            _state("docs", "past", timedelta(seconds=WITHHOLD + 1)),
        ],
    )
    assert (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).pairs == {("docs", TWO)}


async def test_a_source_without_a_verified_time_counts_from_its_creation() -> None:
    """Fails when a source that never ended a turn without an error, or whose time does
    not parse, is judged by anything but its registration's creation."""
    ch = _store(
        [
            _source("docs", "new", ONE, timedelta(hours=2)),
            _source("docs", "old", TWO, timedelta(days=3)),
            _source("docs", "odd", "33333333-3333-4333-8333-333333333333", timedelta(days=3)),
        ],
        [
            _state("docs", "old", None, status="failed"),
            _state("docs", "odd", None, verified_at="soon"),
        ],
    )
    found = await copy_freshness.withheld(ORG, ["docs"], ch=ch)
    assert found.pairs == {("docs", TWO), ("docs", "33333333-3333-4333-8333-333333333333")}


async def test_a_paused_source_is_judged_the_same_way() -> None:
    """Fails when the stamp read asks whether an assignment is paused: a paused
    source's copies are withheld and served by the stamp any other has."""
    ch = _store(
        [_source("docs", "notes", ONE, timedelta(days=30))],
        [_state("docs", "notes", timedelta(days=2))],
    )
    assert (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).pairs == {("docs", ONE)}
    sql = ch.statements(REGISTRY)[0].sql
    assert "paused" not in sql and "config_json" not in sql
    assert "AND active AND credential_mode = 'worker' AND access = 'namespace'" in sql
    assert "worker_subject != ''" in sql


async def test_a_mirrored_source_is_read_for_no_stamp() -> None:
    """Fails when the stamp read takes a source assigned with mirrored access: it keeps
    no copy in the namespace itself, so its stamp would withhold nothing there and only
    turn the namespace's counted reads into the form that reads twice the rows."""
    ch = _store([], [])
    assert not await copy_freshness.withheld(ORG, ["docs"], ch=ch)
    assert "'mirrored'" not in ch.statements(REGISTRY)[0].sql


async def test_the_copies_a_switch_left_are_withheld_whatever_the_source_s_row_says(
    switched: set[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the namespace copies a switch to `mirrored` left are served, by stamp or
    count, while the retirement it queued there waits, with no active row naming the
    source (removed since, or its name taken by a newer source), or when more switches
    than one read may return are read as none."""
    ch = _store([], [])
    switched.add(("docs", ONE))
    held = await copy_freshness.withheld(ORG, ["docs"], ch=ch)
    assert held.pairs == {("docs", ONE)} and held.stale == {("docs", ONE)}
    assert held.hides("docs", assigned_source.assigned_uri(ONE, "page-1"))
    assert not held.hides("wiki", assigned_source.assigned_uri(ONE, "page-1"))
    # Due for deletion: no copy of it is counted as one coming back.
    assert await copy_freshness.waiting_counts(ORG, "docs", NOW, ch=ch) == {}

    monkeypatch.setattr(copy_freshness, "STAMP_READ_ROWS", 1)
    switched.add(("docs", TWO))
    copy_freshness.forget(ORG, "docs")
    assert (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).unread == {"docs"}


async def test_the_first_read_after_a_change_here_is_sequential(clock: ManualClock) -> None:
    """Fails when the read that follows `forget` is not sequential, so a replica behind the
    change answers the stamps from before it for the cache's life; when a read that fails
    spends it; or when a later read, or another namespace's, keeps paying for it."""
    seen: list[bool] = []
    down = False

    def registry(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append(sequential_reads_active())
        if down:
            raise ConnectionError("store down")
        return []

    ch = RecordingCH().on(REGISTRY, registry)
    await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    copy_freshness.forget(ORG, "docs")
    down = True
    with pytest.raises(ConnectionError):
        await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    down = False
    await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    clock.advance(copy_freshness.STAMP_CACHE_SECONDS)
    await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    copy_freshness.forget(ORG, "wiki")
    await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    assert seen == [False, True, True, False]


async def test_a_change_nobody_reads_here_is_let_go_after_the_cache_life(
    clock: ManualClock,
) -> None:
    """Fails when a namespace this process changed but did not read keeps its next read
    sequential past the stamp cache's life, by when every process reads the change, so
    the changed namespaces of a worker's commits pile up with no bound."""
    seen: list[bool] = []

    def registry(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append(sequential_reads_active())
        return []

    ch = RecordingCH().on(REGISTRY, registry)
    copy_freshness.forget(ORG, "docs")
    copy_freshness.forget(ORG, "wiki")
    clock.advance(copy_freshness.STAMP_CACHE_SECONDS - 1)
    await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    clock.advance(1)
    await copy_freshness.stamps(ORG, ["wiki"], ch=ch)
    assert seen == [True, False]
    assert len(copy_freshness._changed) <= 1


async def test_a_restarted_process_reads_the_store_before_it_answers() -> None:
    """Fails when a process with no stamps answers without reading them."""
    states = [_state("docs", "notes", timedelta(hours=1))]
    ch = _store([_source("docs", "notes", ONE, timedelta(days=30))], states)
    assert not (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).pairs

    states[0] = _state("docs", "notes", timedelta(days=2))
    copy_freshness.reset()
    assert (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).pairs == {("docs", ONE)}
    assert _reads(ch) == (2, 2)


async def test_stamps_that_cannot_be_read_answer_every_namespace_unread_and_cache_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read, or one over the row bound, serves a copy, raises to the
    request, goes unnoted, or is kept so that the next request does not read again."""
    reserved = "acl-" + "0" * 24

    def refused(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("store down")

    down = RecordingCH().on(REGISTRY, refused)
    with pytest.raises(ConnectionError):
        await copy_freshness.stamps(ORG, ["docs"], ch=down)
    found = await copy_freshness.withheld(ORG, ["docs", reserved, "wiki"], ch=down)
    assert found == copy_freshness.Withheld(unread=frozenset({"docs", "wiki"}))
    assert degradations.current() == ["knowledge: copy_stamps_unread"]
    assert len(down.statements(REGISTRY)) == 2

    monkeypatch.setattr(copy_freshness, "STAMP_READ_ROWS", 2)
    many = [_source("docs", f"s{n}", ONE, timedelta(days=1)) for n in range(3)]
    ch = _store(many, [])
    with pytest.raises(copy_freshness.StampsUnread):
        await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    assert (await copy_freshness.withheld(ORG, ["docs"], ch=ch)).unread == {"docs"}
    assert _reads(ch) == (2, 0)

    # The next request reads again, and a read that succeeds is served.
    del many[2:]
    assert await copy_freshness.withheld(ORG, ["docs"], ch=ch) == copy_freshness.Withheld()
    assert _reads(ch) == (3, 1)


async def test_a_reserved_name_is_answered_without_a_read() -> None:
    """Fails when a mirror's or a code store's name reaches the store."""
    ch = RecordingCH()
    names = ["acl-" + "a" * 24, "crs-" + "b" * 24]
    assert await copy_freshness.stamps(ORG, names, ch=ch) == dict.fromkeys(names, ())
    assert await copy_freshness.withheld(ORG, names, ch=ch) == copy_freshness.Withheld()
    assert not ch.calls


async def test_the_cache_holds_at_most_its_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the cache keeps more namespaces than its bound, or drops any but the
    one read longest ago."""
    monkeypatch.setattr(copy_freshness._cache, "_maxsize", 3)
    ch = _store([], [])
    for namespace in ("a", "b", "c", "d"):
        await copy_freshness.stamps(ORG, [namespace], ch=ch)
    assert len(copy_freshness._cache) == 3 and (ORG, "a") not in copy_freshness._cache
    await copy_freshness.stamps(ORG, ["b", "c", "d"], ch=ch)
    assert len(ch.statements(REGISTRY)) == 4
    await copy_freshness.stamps(ORG, ["a"], ch=ch)
    assert len(ch.statements(REGISTRY)) == 5


async def test_forget_drops_one_namespace() -> None:
    """Fails when a forgotten namespace is answered from the cache, or another one is
    read again."""
    ch = _store([], [])
    await copy_freshness.stamps(ORG, ["docs", "wiki"], ch=ch)
    copy_freshness.forget(ORG, "docs")
    copy_freshness.forget(ORG, "never-read")
    await copy_freshness.stamps(ORG, ["docs", "wiki"], ch=ch)
    assert [s.params["names"] for s in ch.statements(REGISTRY)] == [["docs", "wiki"], ["docs"]]


async def test_an_address_that_is_no_copy_address_is_never_hidden_and_runs_no_read() -> None:
    ch = RecordingCH()
    assert not await copy_freshness.hidden(ORG, "docs", "ledgers/ballast.md", ch=ch)
    assert not ch.calls and not copy_freshness._cache


async def test_a_copy_address_is_hidden_exactly_when_its_source_is_withheld() -> None:
    """Fails when a withheld source's copy is served by the read of one document, or a
    verified source's copy is not."""
    ch = _store(
        [
            _source("docs", "stale", ONE, timedelta(days=30)),
            _source("docs", "fresh", TWO, timedelta(days=30)),
        ],
        [_state("docs", "stale", timedelta(days=2)), _state("docs", "fresh", timedelta(hours=1))],
    )
    assert await copy_freshness.hidden(
        ORG, "docs", assigned_source.assigned_uri(ONE, "page"), ch=ch
    )
    assert not await copy_freshness.hidden(
        ORG, "docs", assigned_source.assigned_uri(TWO, "page"), ch=ch
    )
    assert _reads(ch) == (1, 1)


async def test_a_list_of_addresses_reads_the_withheld_sources_once() -> None:
    """Fails when `served` keeps a withheld copy or drops another address, reads a
    stamp for a list that holds no copy address, or asks a store that cannot be read
    once for each address of the list."""
    plain = ["ledgers/ballast.md", "ledgers/keel.md"]
    idle = RecordingCH()
    assert await copy_freshness.served(ORG, "docs", plain, ch=idle) == plain
    assert not idle.calls and not copy_freshness._cache

    ch = _store(
        [
            _source("docs", "stale", ONE, timedelta(days=30)),
            _source("docs", "fresh", TWO, timedelta(days=30)),
        ],
        [_state("docs", "stale", timedelta(days=2)), _state("docs", "fresh", timedelta(hours=1))],
    )
    stale, fresh = (assigned_source.assigned_uri(source, "page") for source in (ONE, TWO))
    asked = [stale, plain[0], fresh]
    assert await copy_freshness.served(ORG, "docs", asked, ch=ch) == [plain[0], fresh]

    def refused(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("store down")

    down = RecordingCH().on(REGISTRY, refused)
    copies = [assigned_source.assigned_uri(ONE, f"page-{n}") for n in range(5)]
    assert await copy_freshness.served(ORG, "wiki", [*copies, plain[0]], ch=down) == [plain[0]]
    assert len(down.statements(REGISTRY)) == 1


async def test_withheld_at_reads_the_namespaces_that_store_a_copy_address_once() -> None:
    """Fails when pairs with no copy address read a stamp, when a namespace that stores
    only other addresses is asked, when the namespaces are read in more than one
    statement, or when unread stamps raise without `refuse_unread` or are answered with
    it."""
    plain = [("docs", "ledgers/ballast.md"), ("wiki", "ledgers/keel.md")]
    idle = RecordingCH()
    assert await copy_freshness.withheld_at(ORG, plain, ch=idle) == copy_freshness.Withheld()
    assert not idle.calls and not copy_freshness._cache

    ch = _store(
        [_source("docs", "stale", ONE, timedelta(days=30))],
        [_state("docs", "stale", timedelta(days=2))],
    )
    copies = [("docs", assigned_source.assigned_uri(ONE, "page")), ("team", plain[0][1])]
    held = await copy_freshness.withheld_at(ORG, [*copies, *plain], ch=ch)
    assert held.pairs == {("docs", ONE)} and held.hides(*copies[0])
    assert [s.params["names"] for s in ch.statements(REGISTRY)] == [["docs"]]

    def refused(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("store down")

    down = RecordingCH().on(REGISTRY, refused)
    wiki = [("wiki", assigned_source.assigned_uri(TWO, "page"))]
    assert (await copy_freshness.withheld_at(ORG, wiki, ch=down)).unread == {"wiki"}
    with pytest.raises(copy_freshness.StampsUnread):
        await copy_freshness.withheld_at(ORG, wiki, refuse_unread=True, ch=down)


def test_the_clause_is_built_from_the_prefix_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the prefix or the offset of the source id is written into the term,
    when an empty set yields a term, or when the term names a source without its
    namespace."""
    monkeypatch.setattr(assigned_source, "_COPY_ADDRESSES", "worker-copy/")
    params: dict[str, Any] = {}
    assert (
        assigned_source.withheld_sql([], [], params, fields=lambda pairs: (pairs,)) == ""
        and params == {}
    )

    both = copy_freshness.Withheld(frozenset({("b", TWO), ("a", ONE)}), frozenset({"w", "v"}))
    assert both.sql(params) == (
        "NOT (startsWith(source_uri, {wh_prefix:String}) AND ("
        "(namespace, substring(source_uri, {wh_start:UInt8}, 36)) "
        "IN {wh_pairs:Array(Tuple(String, String))} OR namespace IN {wh_unread:Array(String)}))"
    )
    assert params == {
        "wh_prefix": "worker-copy/",
        "wh_start": 13,
        "wh_pairs": [("a", ONE), ("b", TWO)],
        "wh_unread": ["v", "w"],
    }

    pairs: dict[str, Any] = {}
    assert "wh_unread" not in copy_freshness.Withheld(pairs=frozenset({("a", ONE)})).sql(pairs)
    assert set(pairs) == {"wh_prefix", "wh_start", "wh_pairs"}
    unread: dict[str, Any] = {}
    assert "wh_pairs" not in copy_freshness.Withheld(unread=frozenset({"a"})).sql(unread)
    assert unread == {"wh_prefix": "worker-copy/", "wh_unread": ["a"]}
    assert assigned_source.copy_source_id(f"worker-copy/{ONE}:x") == ONE
    assert assigned_source.copy_source_id(f"source-doc:{ONE}:x") == ""


@pytest.mark.parametrize(
    ("namespace", "source_uri", "hidden"),
    [
        ("docs", assigned_source.assigned_uri(ONE, "page"), True),  # a withheld source's copy
        ("docs", f"source-doc:{ONE}:a-members-own", True),  # any address under its prefix
        ("wiki", assigned_source.assigned_uri(ONE, "page"), False),  # that id elsewhere
        ("docs", assigned_source.assigned_uri(TWO, "page"), False),  # another source's copy
        ("down", assigned_source.assigned_uri(TWO, "page"), True),  # an unread namespace
        ("down", "source-doc:short", True),
        ("down", "ledgers/ballast.md", False),  # an ordinary address there
        ("docs", "ledgers/ballast.md", False),
        ("docs", f"notes/source-doc:{ONE}:page", False),  # the prefix is the start
        ("docs", f"source-doc:{ONE[:20]}", False),  # shorter than a source id
        ("docs", "", False),
    ],
)
def test_hides_follows_the_pair_and_the_unread_namespaces(
    namespace: str, source_uri: str, hidden: bool
) -> None:
    """Fails when the read of one document and a statement would disagree on an address
    (the same table runs through the statement in
    `tests/integration/test_worker_copy_withhold.py`)."""
    held = copy_freshness.Withheld(frozenset({("docs", ONE)}), frozenset({"down"}))
    assert held.hides(namespace, source_uri) is hidden


def _called(tree: ast.AST) -> set[str]:
    """The names a tree refers to, as a bare name or as an attribute."""
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
    }


def test_every_chunk_statement_goes_through_the_checked_where() -> None:
    """Fails when a function of `search.py` that holds a statement over `loom.chunks`
    does not take its WHERE from `_where`, or from `_held_where` and `_leaving_out`
    together, or when the unchecked `_common_where` is named anywhere but in `_held_where`
    and in the mirrored search, whose namespaces hold no assigned source: a leg added
    later cannot read without the check."""
    # A function nested in another is read as part of it.
    functions = {
        node.name: node
        for scope in ast.walk(ast.parse((APP / "search.py").read_text()))
        if isinstance(scope, ast.Module | ast.ClassDef)
        for node in scope.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    reading = {
        name
        for name, node in functions.items()
        if any(
            isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and "FROM loom.chunks" in n.value
            for n in ast.walk(node)
        )
    }
    assert reading == {"_scan"}
    for name in reading:
        called = _called(functions[name])
        assert "_where" in called or {"_held_where", "_leaving_out"} <= called, name

    unchecked: dict[str, set[str]] = {}
    for path in sorted(APP.parent.parent.rglob("*.py")):
        text = path.read_text()
        if "_common_where" not in text:
            continue
        tree = ast.parse(text)
        inside = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and "_common_where" in _called(node)
        }
        unchecked[path.relative_to(APP.parent.parent).as_posix()] = inside
    assert unchecked == {
        "knowledge/app/search.py": {"_held_where"},
        "knowledge/app/source_search.py": {"_statement"},
    }


async def test_the_list_statement_takes_the_term_and_its_values() -> None:
    """Fails when the documents read of a list leaves the term out, or adds one when
    nothing is withheld."""
    ch = RecordingCH().on("FROM loom.documents", [])
    held = copy_freshness.Withheld(pairs=frozenset({("docs", ONE)}))
    await documents_repo.list_with_chunk_counts(ORG, ["docs"], exclude=held.sql, ch=ch)
    await documents_repo.list_with_chunk_counts(
        ORG, ["docs"], exclude=copy_freshness.Withheld().sql, ch=ch
    )
    await documents_repo.list_with_chunk_counts(ORG, ["docs"], ch=ch)
    first, second, third = ch.statements("FROM loom.documents")
    assert " AND NOT (startsWith(source_uri, {wh_prefix:String}) AND (" in first.sql
    assert first.params["wh_pairs"] == [("docs", ONE)] and first.params["wh_start"] == 12
    assert "wh_" not in second.sql and second.sql == third.sql
    assert second.params == third.params


def _numbered(n: int) -> str:
    return f"{n:08d}-1111-4111-8111-111111111111"


def test_withheld_pairs_past_one_form_field_take_further_parameters() -> None:
    """Fails when the pairs of a request are bound in one parameter longer than the
    form field ClickHouse accepts (the statement is refused), or when a pair is lost
    between the parameters."""
    pairs = frozenset(("docs", _numbered(n)) for n in range(3000))
    params: dict[str, Any] = {}
    clause = copy_freshness.Withheld(pairs=pairs).sql(params)
    names = sorted(name for name in params if name.startswith("wh_pairs"))
    assert len(names) > 1 and names[0] == "wh_pairs"
    assert all(ch_params.fits(params[name]) for name in names)
    assert sorted(pair for name in names for pair in params[name]) == sorted(pairs)
    assert all(f"IN {{{name}:Array(Tuple(String, String))}}" in clause for name in names)
    assert clause.count(" OR ") == len(names) - 1


async def test_a_read_of_many_sources_binds_no_parameter_past_one_form_field() -> None:
    """Fails when the stamps of a namespace with thousands of sources, or of thousands
    of namespaces, are read with a parameter longer than the form field ClickHouse
    accepts: the read is refused and every copy of the request is withheld."""
    sources = [
        _source("docs", f"source-{n:05d}", _numbered(n), timedelta(days=3)) for n in range(3000)
    ]
    states = [_state("docs", f"source-{n:05d}", timedelta(hours=1)) for n in range(0, 3000, 3)]
    ch = _store(sources, states)
    found = await copy_freshness.stamps(ORG, ["docs"], ch=ch)
    registry, state = _reads(ch)
    assert registry == 1 and state > 1
    assert all(ch_params.fits(s.params["keys"]) for s in ch.statements(STATES))
    assert len(found["docs"]) == 3000
    assert sum(s.stamp == NOW - timedelta(hours=1) for s in found["docs"]) == 1000

    copy_freshness.reset()
    names = [f"team-namespace-{n:05d}" for n in range(6000)]
    wide = _store([_source(names[-1], "notes", ONE, timedelta(days=3))], [])
    found = await copy_freshness.stamps(ORG, names, ch=wide)
    statements = wide.statements(REGISTRY)
    assert len(statements) > 1 and all(ch_params.fits(s.params["names"]) for s in statements)
    assert sorted(name for s in statements for name in s.params["names"]) == names
    assert len(found) == 6000 and found[names[-1]] and not found[names[0]]


# ---- the two times a source's row shows, and what "withheld" means in a count ----

STAMP = datetime(2030, 4, 20, 9, 30, tzinfo=UTC)


def test_the_two_times_follow_the_stamp_and_the_two_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `withheld_at` is not the stamp plus the smaller bound, when
    `delete_at` is not the stamp plus the copy age bound, or when a bound changed
    between two calls does not move the next call's times."""
    times = copy_freshness.times(STAMP)
    assert times.withheld_at == STAMP + timedelta(seconds=WITHHOLD)
    assert times.delete_at == STAMP + timedelta(seconds=MAX_AGE)

    held = copy_freshness.settings
    monkeypatch.setattr(held, "knowledge_source_worker_copy_withhold_seconds", 3600)
    assert copy_freshness.times(STAMP).withheld_at == STAMP + timedelta(hours=1)
    assert copy_freshness.times(STAMP).delete_at == STAMP + timedelta(seconds=MAX_AGE)


def test_withheld_is_past_the_first_time_and_not_past_the_second() -> None:
    """Fails when a source exactly at its withhold time counts as withheld, when one a
    second past it does not, when one exactly at its deletion time does not, or when
    one a second past its deletion time still does."""
    times = copy_freshness.times(STAMP)
    second = timedelta(seconds=1)
    assert not times.withheld(times.withheld_at)
    assert times.withheld(times.withheld_at + second)
    assert times.withheld(times.delete_at)
    assert not times.withheld(times.delete_at + second)


def test_a_withhold_bound_above_the_delete_bound_is_never_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a withhold bound at or above the copy age bound gives two different
    times, or a moment at which the source counts as withheld: its copies are served
    until they are deleted."""
    held = copy_freshness.settings
    for above in (MAX_AGE, MAX_AGE * 2):
        monkeypatch.setattr(held, "knowledge_source_worker_copy_withhold_seconds", above)
        times = copy_freshness.times(STAMP)
        assert times.withheld_at == times.delete_at == STAMP + timedelta(seconds=MAX_AGE)
        for at in (-1, 0, 1):
            assert not times.withheld(times.delete_at + timedelta(seconds=at))


def test_the_times_of_a_source_without_a_verified_time_count_from_its_creation() -> None:
    """Fails when the times of a source whose state holds no verified time, or one that
    does not parse, count from anything but its creation."""
    from server.knowledge.domain import source_worker_schedule as schedule

    for detail in ({}, {"verified_at": "soon"}):
        stamp = schedule.verified_stamp(schedule.turn_state(detail), created_at=STAMP)
        assert copy_freshness.times(stamp) == copy_freshness.CopyTimes(
            withheld_at=STAMP + timedelta(seconds=WITHHOLD),
            delete_at=STAMP + timedelta(seconds=MAX_AGE),
        )


async def test_the_grouped_count_names_each_asked_source_s_own_key_range() -> None:
    """Fails when the count of the copies of many sources runs a statement a source or
    a statement for no source, holds the sources by anything but each one's own start
    of the sort key (a comparison of the id inside the address gives no key range, so
    the copies of a source nobody asked for are read), or names more sources in one
    statement than `_COUNT_SOURCES`."""
    from server.knowledge.store import sources as source_store

    copies = "FROM loom.documents"
    ch = RecordingCH().on("GROUP BY copy_source", [{"copy_source": ONE, "n": 4}])
    assert await source_store.count_copies_by_source(ORG, "docs", [], ch=ch) == {}
    assert not ch.statements(copies)

    counted = await source_store.count_copies_by_source(ORG, "docs", [TWO, ONE, ONE], ch=ch)
    assert counted == {ONE: 4}
    (statement,) = ch.statements(copies)
    assert statement.params == {
        "org": ORG,
        "ns": "docs",
        "prefix": "source-doc:",
        "actor": "worker:knowledge-source-sync",
        "limit": 2,
        "copy_start": 12,
        "range0": f"source-doc:{ONE}:",
        "range1": f"source-doc:{TWO}:",
    }
    assert (
        "AND (startsWith(source_uri, {range0:String}) "
        "OR startsWith(source_uri, {range1:String})) GROUP BY"
    ) in statement.sql
    assert " IN " not in statement.sql
    await source_store.count_copies_by_source(ORG, "docs", [TWO], ch=ch)
    alone = ch.statements(copies)[-1].params
    assert alone["prefix"] == alone["range0"] == f"source-doc:{TWO}:"

    many = [_numbered(n) for n in range(source_store._COUNT_SOURCES * 2 + 1)]
    await source_store.count_copies_by_source(ORG, "docs", many, ch=ch)
    cut = ch.statements(copies)[2:]
    named = [[value for name, value in s.params.items() if name.startswith("range")] for s in cut]
    assert [len(some) for some in named] == [
        source_store._COUNT_SOURCES,
        source_store._COUNT_SOURCES,
        1,
    ]
    assert [s.params["limit"] for s in cut] == [len(some) for some in named]
    assert sorted(r for some in named for r in some) == sorted(f"source-doc:{i}:" for i in many)
    assert [s.sql.count("startsWith(source_uri, {range") for s in cut] == [len(n) for n in named]


# ---- what the weekly reminder counts of a namespace's assigned sources ----

THREE = "33333333-3333-4333-8333-333333333333"


async def test_waiting_counts_hold_the_withheld_sources_and_the_earliest_deletion() -> None:
    """Fails when a served source is counted, a withheld one is not, the deletion time
    is not the earliest among the withheld, or a naive `now` is not read as UTC."""
    ch = _store(
        [
            _source("docs", "served", ONE, timedelta(days=30)),
            _source("docs", "late", TWO, timedelta(days=30)),
            _source("docs", "later", THREE, timedelta(days=30)),
        ],
        [
            _state("docs", "served", timedelta(hours=1)),
            _state("docs", "late", timedelta(days=2)),
            _state("docs", "later", timedelta(days=5)),
        ],
    )
    first = NOW - timedelta(days=5) + timedelta(seconds=MAX_AGE)
    counted = {"sources_withheld": 2, "sources_delete_at": int(first.timestamp())}
    assert await copy_freshness.waiting_counts(ORG, "docs", NOW, ch=ch) == counted
    naive = NOW.replace(tzinfo=None)
    assert await copy_freshness.waiting_counts(ORG, "docs", naive, ch=ch) == counted
    # The stamps are the kept ones the withhold check reads: one read for both calls.
    assert _reads(ch) == (1, 1)


async def test_a_source_past_its_deletion_time_is_not_counted() -> None:
    """Fails when a source whose deletion time has passed is counted, or its time is
    answered as the first deletion: its copies are gone or going."""
    ch = _store(
        [
            _source("docs", "gone", ONE, timedelta(days=30)),
            _source("docs", "late", TWO, timedelta(days=30)),
        ],
        [
            _state("docs", "gone", timedelta(seconds=MAX_AGE + 1)),
            _state("docs", "late", timedelta(seconds=MAX_AGE)),
        ],
    )
    assert await copy_freshness.waiting_counts(ORG, "docs", NOW, ch=ch) == {
        "sources_withheld": 1,
        "sources_delete_at": int(NOW.timestamp()),
    }
    second_later = NOW + timedelta(seconds=1)
    assert await copy_freshness.waiting_counts(ORG, "docs", second_later, ch=ch) == {}


async def test_no_withheld_source_answers_no_key() -> None:
    """Fails when a namespace with no assigned source, or with none withheld, answers a
    zero: a present key means at least one source."""
    ch = _store(
        [
            _source("docs", "fresh", ONE, timedelta(days=30)),
            _source("docs", "at", TWO, timedelta(days=30)),
        ],
        [
            _state("docs", "fresh", timedelta(hours=1)),
            _state("docs", "at", timedelta(seconds=WITHHOLD)),
        ],
    )
    assert await copy_freshness.waiting_counts(ORG, "docs", NOW, ch=ch) == {}
    assert await copy_freshness.waiting_counts(ORG, "empty", NOW, ch=ch) == {}


async def test_waiting_counts_raise_when_the_stamps_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read, or one over the row bound, becomes a zero, an empty
    map or a count of every source, or is noted as a degraded read of a request."""

    def refused(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("store down")

    down = RecordingCH().on(REGISTRY, refused)
    with pytest.raises(ConnectionError):
        await copy_freshness.waiting_counts(ORG, "docs", NOW, ch=down)

    late = [_source("docs", "late", ONE, timedelta(days=30))]
    stateless = RecordingCH().on(REGISTRY, late).on(STATES, refused)
    with pytest.raises(ConnectionError):
        await copy_freshness.waiting_counts(ORG, "docs", NOW, ch=stateless)

    monkeypatch.setattr(copy_freshness, "STAMP_READ_ROWS", 2)
    many = [_source("docs", f"s{n}", ONE, timedelta(days=3)) for n in range(3)]
    with pytest.raises(copy_freshness.StampsUnread):
        await copy_freshness.waiting_counts(ORG, "docs", NOW, ch=_store(many, []))
    assert degradations.current() == []
