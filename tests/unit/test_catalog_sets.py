"""A namespace's document sets as the catalogue counts and reads them (`catalog_sets`):
the two counting statements, the background refresh a read starts and never waits for,
and the generation of rows a refresh keeps."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.slots import loop_semaphore
from server.knowledge.app import catalog_sets
from server.knowledge.domain.catalog_card import RESERVED_PREFIXES
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store.catalog import SETS_SOURCE, stat_row
from tests.unit.ch_fake import RecordingCH

ORG, NS, OTHER = "acme", "support", "finance"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
HOSTILE = "x' OR 1=1 --"


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    monkeypatch.setattr(catalog_sets, "utc_now", lambda: NOW)
    return NOW


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The refreshes a read starts, by name and the coroutine's own name; none runs."""
    out: list[tuple[str, str]] = []

    def create_deferred_task(coro: Coroutine[Any, Any, Any], *, name: str) -> None:
        out.append((name, coro.cr_frame.f_locals["namespace"]))
        coro.close()

    monkeypatch.setattr(catalog_sets, "create_deferred_task", create_deferred_task)
    return out


def _marker(
    namespace: str, written: datetime, generation: datetime | None, *, failed: bool = False
) -> tuple[datetime, str]:
    body: dict[str, Any] = {"failed": True} if failed else {}
    if generation is not None:
        body["sets"] = {"at": generation.isoformat(), "digest": "d"}
    return written, json.dumps(body)


def _set_row(namespace: str, kind: Any, tag: str, n: int, at: datetime) -> dict[str, Any]:
    return dict(
        stat_row(
            ORG,
            namespace,
            SETS_SOURCE,
            home_namespace=namespace,
            source_name="",
            kind=kind,
            computed_at=at,
            item_key=tag,
            documents=n,
            newest_at=at - timedelta(days=1),
        )
    )


def _stores(
    monkeypatch: pytest.MonkeyPatch,
    markers: dict[str, tuple[datetime, str]],
    rows: list[dict[str, Any]],
    asked: list[Any] | None = None,
    *,
    newer: dict[str, tuple[datetime, str]] | None = None,
) -> None:
    """The stats store: `markers`, and `newer`, a later `sets` row of a namespace."""

    async def newest_sets(org: str, nss: Any, *, at_or_before: datetime | None = None) -> Any:
        if asked is not None:
            asked.append(("markers", at_or_before))
        out: dict[str, tuple[datetime, str]] = {}
        for ns, (at, body) in [*markers.items(), *(newer or {}).items()]:
            if ns in nss and (at_or_before is None or at <= at_or_before):
                if ns not in out or out[ns][0] < at.replace(tzinfo=None):
                    out[ns] = (at.replace(tzinfo=None), body)  # naive, as the client reads it
        return out

    async def read_stats(org: str, keys: Any) -> Any:
        if asked is not None:
            asked.append(("rows", sorted(keys)))
        wanted = set(keys)
        return [
            r
            for r in rows
            if (r["namespace"], r["source_id"], r["kind"], r["computed_at"]) in wanted
        ]

    monkeypatch.setattr(catalog_store, "newest_sets", newest_sets)
    monkeypatch.setattr(catalog_store, "read_stats", read_stats)


async def test_the_counting_statements_bind_every_value(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().on("FROM loom.documents FINAL", []).install(monkeypatch)
    await catalog_store.pushed_sets(
        HOSTILE, HOSTILE, reserved=catalog_sets.RESERVED_RE, actors=["worker:a"], top=20
    )
    await catalog_store.repo_sets(HOSTILE, HOSTILE, root="repo-doc:", actor="worker:b", limit=9)
    pushed, repos = ch.statements("FROM loom.documents FINAL")
    for s in (pushed, repos):
        assert HOSTILE not in s.sql and "repo-doc:" not in s.sql
        assert "access_json = ''" in s.sql and "user_id = '-'" in s.sql
        assert "superseded_at IS NULL" in s.sql
        assert (s.params["org"], s.params["ns"]) == (HOSTILE, HOSTILE)
    assert "NOT match(x, {reserved:String})" in pushed.sql
    assert "actor NOT IN {actors:Array(String)}" in pushed.sql
    assert (pushed.params["actors"], pushed.params["top"]) == (["worker:a"], 20)
    assert pushed.params["reserved"] == catalog_sets.RESERVED_RE
    assert "startsWith(source_uri, {root:String})" in repos.sql
    assert (repos.params["root"], repos.params["actor"]) == ("repo-doc:", "worker:b")
    assert (repos.params["tag"], repos.params["limit"]) == ("repo:", 9)


async def test_the_sets_markers_read_is_pinned_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().on(f"FROM {catalog_store.TABLE_STATS}", []).install(monkeypatch)
    await catalog_store.newest_sets(ORG, [NS, OTHER, NS])
    await catalog_store.newest_sets(ORG, [NS], at_or_before=NOW)
    free, pinned = ch.statements(f"FROM {catalog_store.TABLE_STATS}")
    assert "computed_at <= {at:DateTime64(3, 'UTC')}" not in free.sql
    assert "computed_at <= {at:DateTime64(3, 'UTC')}" in pinned.sql and pinned.params["at"] == NOW
    assert (free.params["nss"], free.params["limit"]) == ([OTHER, NS], 2)
    assert free.params["none"] == SETS_SOURCE and "kind = 'sets'" in free.sql


def test_the_reserved_pattern_leaves_out_every_tag_loom_writes_and_a_page_property() -> None:
    reserved = re.compile(catalog_sets.RESERVED_RE)
    assert RESERVED_PREFIXES
    for prefix in RESERVED_PREFIXES:
        assert reserved.search(f"{prefix}x"), prefix
    assert reserved.search("prop-status:done")
    for tag in ("archive:chat", "team:support", "x-source:y", "sourcery"):
        assert not reserved.search(tag), tag


def test_a_namespace_never_counted_is_pending_and_starts_one_refresh(
    monkeypatch: pytest.MonkeyPatch, now: datetime, started: list[tuple[str, str]]
) -> None:
    asked: list[Any] = []
    _stores(monkeypatch, {}, [], asked)
    read = asyncio.run(catalog_sets.read(ORG, [NS], at_or_before=None))
    assert (read.pending, read.unread, read.rows, read.newest) == ((NS,), (), {}, None)
    assert started == [("catalog-sets", NS)]
    assert asked == [("markers", None), ("rows", [])]


def test_a_replica_starts_one_refresh_a_window_whatever_the_reads(
    monkeypatch: pytest.MonkeyPatch, now: datetime, started: list[tuple[str, str]]
) -> None:
    """The reads after the first start no refresh of their own until SETS_FRESH_S has
    passed, so a busy catalogue takes the lease once a window, not once a read."""
    _stores(monkeypatch, {}, [])
    for _ in range(3):
        read = asyncio.run(catalog_sets.read(ORG, [NS, OTHER], at_or_before=None))
        assert read.pending == (NS, OTHER)
    assert started == [("catalog-sets", NS), ("catalog-sets", OTHER)]


def test_a_count_that_failed_with_no_generation_reads_as_unread(
    monkeypatch: pytest.MonkeyPatch, now: datetime, started: list[tuple[str, str]]
) -> None:
    """A namespace whose count failed is unread, never pending forever; one whose count
    failed while a generation stands is served from it."""
    at = now - timedelta(minutes=5)
    rows = [_set_row(OTHER, "pushed", "archive:chat", 4, at)]
    markers = {
        NS: _marker(NS, at, None, failed=True),
        OTHER: _marker(OTHER, at, at, failed=True),
    }
    _stores(monkeypatch, markers, rows)
    read = asyncio.run(catalog_sets.read(ORG, [NS, OTHER], at_or_before=None))
    assert (read.unread, read.pending, started) == ((NS,), (), [])
    assert [r["documents"] for r in read.rows[OTHER]] == [4]


def test_a_fresh_generation_is_served_and_starts_no_refresh(
    monkeypatch: pytest.MonkeyPatch, now: datetime, started: list[tuple[str, str]]
) -> None:
    at = now - timedelta(minutes=5)
    rows = [
        _set_row(NS, "pushed", "archive:chat", 1000, at),
        _set_row(NS, "repo_set", "repo:a", 3, at),
    ]
    _stores(monkeypatch, {NS: _marker(NS, at, at)}, rows)
    read = asyncio.run(catalog_sets.read(ORG, [NS], at_or_before=None))
    assert read.pending == () and read.newest == at and started == []
    assert sorted((r["kind"], r["item_key"]) for r in read.rows[NS]) == [
        ("pushed", "archive:chat"),
        ("repo_set", "repo:a"),
    ]


def test_a_stale_generation_is_served_while_a_refresh_starts(
    monkeypatch: pytest.MonkeyPatch, now: datetime, started: list[tuple[str, str]]
) -> None:
    """A marker older than SETS_FRESH_S names the generation that still stands: it is
    served, and the read starts a refresh without waiting for it."""
    written = now - timedelta(seconds=catalog_sets.SETS_FRESH_S)
    generation = now - timedelta(hours=5)  # unchanged since: only the marker was rewritten
    rows = [_set_row(NS, "pushed", "archive:chat", 7, generation)]
    _stores(monkeypatch, {NS: _marker(NS, written, generation)}, rows)
    read = asyncio.run(catalog_sets.read(ORG, [NS], at_or_before=None))
    assert [r["documents"] for r in read.rows[NS]] == [7]
    assert started == [("catalog-sets", NS)] and read.newest == written


def test_a_pinned_read_starts_no_refresh_and_reads_what_stood_then(
    monkeypatch: pytest.MonkeyPatch, now: datetime, started: list[tuple[str, str]]
) -> None:
    old, new = now - timedelta(hours=2), now - timedelta(minutes=1)
    rows = [_set_row(NS, "pushed", "a", 1, old), _set_row(NS, "pushed", "a", 2, new)]
    markers = {NS: _marker(NS, old, old)}
    _stores(monkeypatch, markers, rows)
    read = asyncio.run(catalog_sets.read(ORG, [NS, OTHER], at_or_before=old))
    assert [r["documents"] for r in read.rows[NS]] == [1]
    assert read.pending == (OTHER,) and started == []


def test_a_pinned_read_serves_only_the_sets_the_newest_generation_holds(
    monkeypatch: pytest.MonkeyPatch, now: datetime, started: list[tuple[str, str]]
) -> None:
    """A later page counts by the generation its first page read, and serves none of its
    sets the newest generation no longer holds, such as a tag whose documents were deleted
    since; one read of rows when the generation that stood then still stands."""
    old, new = now - timedelta(hours=2), now - timedelta(minutes=1)
    rows = [
        _set_row(NS, "pushed", "archive:chat", 1, old),
        _set_row(NS, "pushed", "archive:gone", 5, old),
        _set_row(NS, "pushed", "archive:chat", 2, new),
    ]
    asked: list[Any] = []
    _stores(
        monkeypatch, {NS: _marker(NS, old, old)}, rows, asked, newer={NS: _marker(NS, new, new)}
    )
    read = asyncio.run(catalog_sets.read(ORG, [NS], at_or_before=old))
    assert [(r["item_key"], r["documents"]) for r in read.rows[NS]] == [("archive:chat", 1)]
    assert read.newest == new and started == []
    assert [a for a in asked if a[0] == "rows"] == [
        ("rows", [(NS, SETS_SOURCE, "pushed", old), (NS, SETS_SOURCE, "repo_set", old)]),
        ("rows", [(NS, SETS_SOURCE, "pushed", new), (NS, SETS_SOURCE, "repo_set", new)]),
    ]
    asked.clear()
    read = asyncio.run(catalog_sets.read(ORG, [NS], at_or_before=new))
    assert [(r["item_key"], r["documents"]) for r in read.rows[NS]] == [("archive:chat", 2)]
    assert len([a for a in asked if a[0] == "rows"]) == 1


def test_a_failed_read_names_the_namespaces_unread(
    monkeypatch: pytest.MonkeyPatch, now: datetime, started: list[tuple[str, str]]
) -> None:
    noted: list[tuple[str, str]] = []

    async def fails(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("the stats read failed")

    monkeypatch.setattr(catalog_store, "newest_sets", fails)
    monkeypatch.setattr(
        catalog_sets.degradations, "partial", lambda op, reason, *a: noted.append((op, reason))
    )
    read = asyncio.run(catalog_sets.read(ORG, [NS, OTHER], at_or_before=None))
    assert (read.unread, read.pending, started) == ((NS, OTHER), (), [])
    assert noted == [("knowledge.catalog", "sets_unread")]


class _Refresh:
    """The refresh's stores: the fleet gate, the lease and the two counts."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fleet = True
        self.lease: object | None = object()
        self.leases: list[tuple[str, float]] = []
        self.before: tuple[datetime, str] | None = None
        self.pushed = [{"tag": "archive:chat", "documents": 1000, "newest_at": NOW}]
        self.repos = [{"tag": "repo:0123456789", "documents": 3, "newest_at": None}]
        self.written: list[dict[str, Any]] = []
        self.fails = False
        self.marker_fails = False
        self.noted: list[str] = []
        self.fleet_reads = 0

        async def require_stats_fleet() -> bool:
            self.fleet_reads += 1
            return self.fleet

        async def take(name: str, *, ttl_s: float) -> object | None:
            self.leases.append((name, ttl_s))
            return self.lease

        async def pushed_sets(org: str, ns: str, **kw: Any) -> Any:
            if self.fails:
                raise RuntimeError("the count timed out")
            return self.pushed

        async def repo_sets(org: str, ns: str, **kw: Any) -> Any:
            return self.repos

        async def newest_sets(org: str, nss: Any, **kw: Any) -> Any:
            if self.marker_fails:
                raise RuntimeError("the marker read timed out")
            return {NS: self.before} if self.before else {}

        async def write_stats(rows: Any) -> None:
            self.written += [dict(r) for r in rows]

        monkeypatch.setattr(catalog_sets.catalog_stats, "require_stats_fleet", require_stats_fleet)
        monkeypatch.setattr(catalog_sets.leases, "take", take)
        monkeypatch.setattr(catalog_store, "pushed_sets", pushed_sets)
        monkeypatch.setattr(catalog_store, "repo_sets", repo_sets)
        monkeypatch.setattr(catalog_store, "newest_sets", newest_sets)
        monkeypatch.setattr(catalog_store, "write_stats", write_stats)
        monkeypatch.setattr(
            catalog_sets.degradations, "partial", lambda op, reason, *a: self.noted.append(reason)
        )

    def run(self) -> None:
        asyncio.run(catalog_sets.refresh(ORG, NS))


def test_a_refresh_keeps_the_sets_and_a_marker_naming_their_generation(
    monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    world = _Refresh(monkeypatch)
    world.run()
    assert world.leases == [(f"catalog-sets:{ORG}:{NS}", catalog_sets.SETS_FRESH_S)]
    rows = {(r["kind"], r["item_key"]): r for r in world.written}
    assert set(rows) == {("pushed", "archive:chat"), ("repo_set", "repo:0123456789"), ("sets", "")}
    assert {r["computed_at"] for r in world.written} == {NOW}
    assert {(r["namespace"], r["source_id"], r["home_namespace"]) for r in world.written} == {
        (NS, SETS_SOURCE, NS)
    }
    assert rows[("pushed", "archive:chat")]["documents"] == 1000
    assert rows[("repo_set", "repo:0123456789")]["newest_at"] is None
    marker = json.loads(rows[("sets", "")]["body"])["sets"]
    assert marker["at"] == NOW.isoformat() and marker["digest"]
    assert world.noted == []


def test_an_unchanged_count_writes_the_marker_alone(
    monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    world = _Refresh(monkeypatch)
    world.run()
    digest = json.loads(next(r for r in world.written if r["kind"] == "sets")["body"])["sets"]
    earlier = now - timedelta(hours=1)
    world.before = (earlier, json.dumps({"sets": {**digest, "at": earlier.isoformat()}}))
    world.written.clear()
    world.run()
    assert [r["kind"] for r in world.written] == ["sets"]
    assert json.loads(world.written[0]["body"])["sets"]["at"] == earlier.isoformat()


def test_nothing_is_counted_before_the_fleet_runs_the_tables_migration(
    monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    world = _Refresh(monkeypatch)
    world.fleet = False
    world.run()
    assert (world.leases, world.written) == ([], [])


def test_a_held_lease_counts_nothing(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    world = _Refresh(monkeypatch)
    world.lease = None
    world.run()
    assert len(world.leases) == 1 and world.written == []


def test_a_failed_count_says_so_and_keeps_the_generation_that_stands(
    monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    """A failed count writes its marker alone: one naming no generation when none stood,
    else one naming the generation that stood, so it is still served."""
    world = _Refresh(monkeypatch)
    world.fails = True
    world.run()
    [marker] = world.written
    assert (marker["kind"], marker["computed_at"]) == ("sets", NOW)
    assert json.loads(marker["body"]) == {"failed": True}
    assert world.noted == ["sets_unread"]

    earlier = now - timedelta(hours=1)
    stood = {"at": earlier.isoformat(), "digest": "d"}
    world.before = (earlier, json.dumps({"sets": stood}))
    world.written.clear()
    world.run()
    [marker] = world.written
    assert json.loads(marker["body"]) == {"sets": stood, "failed": True}


def test_a_count_whose_marker_read_failed_says_so_too(
    monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    """A failed read of the generation that stands fails the count as a failed statement
    does: its marker names no generation, so the namespace reads as unread, not pending,
    until the next count."""
    world = _Refresh(monkeypatch)
    world.marker_fails = True
    world.run()
    [marker] = world.written
    assert (marker["kind"], json.loads(marker["body"])) == ("sets", {"failed": True})
    assert world.noted == ["sets_unread"]


def test_a_count_stamps_its_rows_once_its_statements_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rows of a count, its marker and the generation the marker names carry the time
    the counts were read, not the time the count began: a row stamped before a long count
    lands after a catalogue's first page read the stats, yet a later page of that chain,
    which reads the rows stamped by its first page's time, would read it."""
    world = _Refresh(monkeypatch)
    clock = [NOW]
    monkeypatch.setattr(catalog_sets, "utc_now", lambda: clock[0])

    async def pushed_sets(org: str, ns: str, **kw: Any) -> Any:
        clock[0] = NOW + timedelta(seconds=25)  # a count statement that ran 25 s
        return world.pushed

    monkeypatch.setattr(catalog_store, "pushed_sets", pushed_sets)
    world.run()
    counted = NOW + timedelta(seconds=25)
    assert {r["computed_at"] for r in world.written} == {counted}
    marker = next(r for r in world.written if r["kind"] == "sets")
    assert json.loads(marker["body"])["sets"]["at"] == counted.isoformat()


def test_a_refresh_with_no_free_slot_counts_nothing_and_leaves_its_namespace_to_the_next_read(
    monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    """Of refreshes started together, SETS_AT_ONCE count. The others wait for no slot:
    they take no lease, write nothing and end their namespace's hold, so a later read
    starts them again, and refreshes started faster than counts end never queue up."""
    world = _Refresh(monkeypatch)
    running, most = 0, 0
    tasks: list[Coroutine[Any, Any, Any]] = []

    async def pushed_sets(org: str, ns: str, **kw: Any) -> Any:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return []

    def create_deferred_task(coro: Coroutine[Any, Any, Any], *, name: str) -> None:
        tasks.append(coro)

    monkeypatch.setattr(catalog_store, "pushed_sets", pushed_sets)
    monkeypatch.setattr(catalog_sets, "create_deferred_task", create_deferred_task)
    namespaces = [f"ns-{n}" for n in range(5)]
    for ns in namespaces:
        catalog_sets._start(ORG, ns)
    assert len(tasks) == 5

    async def run_all() -> None:
        await asyncio.gather(*tasks)

    asyncio.run(run_all())
    counted = [ns for ns in namespaces if any(r["namespace"] == ns for r in world.written)]
    assert most == len(counted) == len(world.leases) == catalog_sets.SETS_AT_ONCE
    assert world.fleet_reads == catalog_sets.SETS_AT_ONCE  # the others read no heartbeats
    assert {name for name, _ in world.leases} == {f"catalog-sets:{ORG}:{ns}" for ns in counted}
    held = {ns for ns in namespaces if catalog_sets._STARTED.left((ORG, ns)) > 0}
    assert held == set(counted) and world.noted == []
    tasks.clear()
    for ns in namespaces:
        catalog_sets._start(ORG, ns)
    assert len(tasks) == 5 - catalog_sets.SETS_AT_ONCE  # the next read starts the rest
    for coro in tasks:
        coro.close()


def test_a_refresh_that_finds_no_free_slot_reads_no_heartbeats(
    monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    """A refresh that finds every slot taken by a long count reads nothing before it ends
    its namespace's hold, not even the replicas' heartbeats, so the reads that start it
    again while the counts run cost no heartbeat read each."""
    world = _Refresh(monkeypatch)
    key = (ORG, NS)

    async def with_every_slot_taken() -> None:
        slots = loop_semaphore(catalog_sets._SLOTS, catalog_sets.SETS_AT_ONCE)
        for _ in range(catalog_sets.SETS_AT_ONCE):
            await slots.acquire()
        catalog_sets._STARTED.hold([key], catalog_sets.SETS_FRESH_S)
        await catalog_sets.refresh(ORG, NS)

    asyncio.run(with_every_slot_taken())
    assert (world.fleet_reads, world.leases, world.written, world.noted) == (0, [], [], [])
    assert catalog_sets._STARTED.left(key) == 0
