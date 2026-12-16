"""The per-commit payload cache of the code ops (`server/code/app/commit_cache.py`): the
caller's process cache first, then `loom.code_commit_cache`, one read and one build per
entry at a time."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.app import commit_cache as cc
from server.code.app.commit_cache import CommitCache, canonical_json
from server.code.store.index.commit_cache import (
    COMMIT_CACHE_COLUMNS,
    COMMIT_CACHE_TABLE,
    CommitCacheMixin,
)
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, KeptCH, migration

SHA = "a" * 40
OTHER = "b" * 40


class _Store:
    """The two statements CommitCache sends, recorded. A read answers what the table held
    when it was sent and suspends before it answers, as a round trip does."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str, str], str] = {}
        self.reads: list[tuple[str, str, str, str]] = []
        self.inserts: list[dict[str, Any]] = []
        self.read_error: Exception | None = None
        self.write_error: Exception | None = None
        self.stall: asyncio.Event | None = None  # the next read answers once it is set
        self.write_gate: asyncio.Event | None = None  # every write waits for it

    async def commit_cache_row(self, org: str, ns: str, key: str, *, commit: str) -> str | None:
        self.reads.append((org, ns, key, commit))
        if self.read_error is not None:
            raise self.read_error
        text = self.rows.get((org, ns, key, commit))
        stall, self.stall = self.stall, None
        await (stall.wait() if stall is not None else asyncio.sleep(0))
        return text

    async def insert_commit_cache_row(
        self, org: str, ns: str, key: str, *, commit: str, kind: str, payload: str
    ) -> None:
        if self.write_gate is not None:
            await self.write_gate.wait()
        if self.write_error is not None:
            raise self.write_error
        payload.encode()  # as the driver does: a lone surrogate raises
        self.inserts.append(
            {"org": org, "namespace": ns, "key": key, "commit": commit, "kind": kind}
        )
        self.rows[(org, ns, key, commit)] = payload


@pytest.fixture
async def store(monkeypatch) -> AsyncIterator[_Store]:
    stub = _Store()
    monkeypatch.setattr(cc, "CodeRepo", lambda: stub)
    yield stub
    if stub.write_gate is not None:
        stub.write_gate.set()
    await _written()


async def _written() -> None:
    """Wait for the table writes the builds left running."""
    await asyncio.gather(*cc._TASKS)


def _l1(kind: str = "diagram") -> TtlCache[tuple[str, str, str, str], str]:
    return TtlCache(900, name=f"code.commit.{kind}", maxsize=256)


def _cache(kind: str = "diagram", version: int = 1) -> CommitCache:
    return CommitCache(kind, version=version, l1=_l1(kind))


# ---- construction and keys


def test_the_key_names_the_kind_and_version_and_ignores_mapping_order():
    cache = _cache("read_bundle", version=3)
    key = cache.key({"prefix": "src/", "budget": 12000, "nested": {"b": 1, "a": 2}})
    assert re.fullmatch(r"commit:read_bundle:v3:[0-9a-f]{32}", key)
    assert key == cache.key({"nested": {"a": 2, "b": 1}, "budget": 12000, "prefix": "src/"})
    assert key != cache.key({"prefix": "src/", "budget": 12001, "nested": {"b": 1, "a": 2}})
    newer = _cache("read_bundle", version=4).key({"x": 1})
    assert newer.startswith("commit:read_bundle:v4:") and newer != cache.key({"x": 1})
    assert canonical_json({"b": 1, "a": [1, {"d": 0, "c": 0}]}) == '{"a":[1,{"c":0,"d":0}],"b":1}'


async def test_a_key_part_json_cannot_encode_raises(store):
    # a set's str() follows the hash seed, so it would key one entry differently per replica
    cache = _cache()
    for parts in ({"paths": frozenset({"a.py", "b.py"})}, {"paths": {"a.py"}}):
        with pytest.raises(TypeError):
            cache.key(parts)
        with pytest.raises(TypeError):
            await cache.get("acme", "repo", parts, commit=SHA)
    assert store.reads == []


@pytest.mark.parametrize(
    ("kind", "version", "name"),
    [
        ("diagram", 1, "code.commit.read_bundle"),  # the process cache of another kind
        ("Diagram", 1, "code.commit.Diagram"),  # not a kind
        ("", 1, "code.commit."),
        ("diagram", 0, "code.commit.diagram"),  # a version below 1
    ],
)
def test_a_mismatched_cache_name_a_bad_kind_or_version_raises(kind: str, version: int, name: str):
    with pytest.raises(ValueError):
        CommitCache(kind, version=version, l1=TtlCache(900, name=name))


# ---- get and put


async def test_a_malformed_commit_reads_nothing_and_writes_nothing(store):
    cache = _cache()
    for commit in ("", "abc", SHA.upper(), SHA + "0", "HEAD"):
        await cache.put("acme", "repo", {"x": 1}, commit=commit, payload={"v": 1})
        assert await cache.get("acme", "repo", {"x": 1}, commit=commit) is None
    assert store.reads == [] and store.inserts == []


async def test_an_l1_hit_makes_no_store_call(store):
    cache = _cache()
    await cache.put("acme", "repo", {"x": 1}, commit=SHA, payload={"v": 1})
    store.reads.clear()
    assert await cache.get("acme", "repo", {"x": 1}, commit=SHA) == {"v": 1}
    assert store.reads == []


async def test_an_l1_miss_with_an_l2_hit_fills_l1(store):
    writer, reader = _cache(), _cache()  # two replicas: their process caches are their own
    await writer.put("acme", "repo", {"x": 1}, commit=SHA, payload={"v": 1})
    assert await reader.get("acme", "repo", {"x": 1}, commit=SHA) == {"v": 1}
    assert len(store.reads) == 1
    assert await reader.get("acme", "repo", {"x": 1}, commit=SHA) == {"v": 1}
    assert len(store.reads) == 1, "the second read is served by the process cache"


async def test_an_entry_answers_only_its_own_namespace_and_commit(store):
    cache = _cache()
    await cache.put("acme", "repo", {"x": 1}, commit=SHA, payload={"v": 1})
    assert await cache.get("acme", "other", {"x": 1}, commit=SHA) is None
    assert await cache.get("other", "repo", {"x": 1}, commit=SHA) is None
    assert await cache.get("acme", "repo", {"x": 1}, commit=OTHER) is None


async def test_an_l2_failure_reads_as_a_miss(store):
    store.read_error = RuntimeError("ClickHouse down")
    assert await _cache().get("acme", "repo", {"x": 1}, commit=SHA) is None


async def test_an_l2_write_failure_keeps_the_process_entry(store):
    store.write_error = RuntimeError("ClickHouse down")
    cache = _cache()
    await cache.put("acme", "repo", {"x": 1}, commit=SHA, payload={"v": 1})
    assert await cache.get("acme", "repo", {"x": 1}, commit=SHA) == {"v": 1}

    async def build() -> dict[str, Any]:
        return {"v": 2}

    got = await cache.get_or_build("acme", "repo", {"x": 2}, commit=SHA, build=build)
    assert got == ({"v": 2}, True)
    await _written()  # the build's failed write raises nowhere
    assert await cache.get("acme", "repo", {"x": 2}, commit=SHA) == {"v": 2}


async def test_a_payload_over_the_cap_stays_in_the_process_cache(store, monkeypatch):
    monkeypatch.setattr(settings, "code_search_memo_max_payload_bytes", 64)
    cache = _cache()
    await cache.put("acme", "repo", {"x": 1}, commit=SHA, payload={"text": "y" * 100})
    assert store.inserts == []
    assert await cache.get("acme", "repo", {"x": 1}, commit=SHA) == {"text": "y" * 100}
    await cache.put("acme", "repo", {"x": 2}, commit=SHA, payload={"text": "small"})
    assert len(store.inserts) == 1
    monkeypatch.setattr(settings, "code_search_memo_max_payload_bytes", 0)  # no cap
    await cache.put("acme", "repo", {"x": 3}, commit=SHA, payload={"text": "y" * 1000})
    assert len(store.inserts) == 2


async def test_a_lone_surrogate_in_a_part_or_a_payload_raises_nowhere(store, monkeypatch):
    # A label read from JSON can hold one: the store refuses the row, the process cache keeps it
    monkeypatch.setattr(settings, "code_search_memo_max_payload_bytes", 200_000)
    cache = _cache()
    key = cache.key({"name": "\ud800"})
    assert re.fullmatch(r"commit:diagram:v1:[0-9a-f]{32}", key)
    assert key != cache.key({"name": "\udfff"})

    async def build() -> dict[str, Any]:
        return {"label": "\ud800"}

    got, _ = await cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
    assert got == {"label": "\ud800"}
    await cache.put("acme", "repo", {"x": 2}, commit=SHA, payload={"label": "\ud800"})
    await _written()
    assert store.inserts == []
    assert await cache.get("acme", "repo", {"x": 2}, commit=SHA) == {"label": "\ud800"}


async def test_the_l2_row_names_its_kind_and_commit(store):
    cache = _cache("rename_plan", version=2)
    await cache.put("acme", "repo", {"symbol": "f"}, commit=SHA, payload={"v": 1})
    assert store.inserts == [
        {
            "org": "acme",
            "namespace": "repo",
            "key": cache.key({"symbol": "f"}),
            "commit": SHA,
            "kind": "rename_plan",
        }
    ]


async def test_get_returns_a_fresh_object_each_time(store):
    cache = _cache()
    await cache.put("acme", "repo", {"x": 1}, commit=SHA, payload={"rows": [1, 2]})
    first = await cache.get("acme", "repo", {"x": 1}, commit=SHA)
    assert first is not None
    first["rows"].append(3)
    assert await cache.get("acme", "repo", {"x": 1}, commit=SHA) == {"rows": [1, 2]}


async def test_an_unreadable_row_is_a_miss(store):
    cache = _cache()
    store.rows[("acme", "repo", cache.key({"x": 1}), SHA)] = "[1, 2]"  # JSON, not an object
    assert await cache.get("acme", "repo", {"x": 1}, commit=SHA) is None
    store.rows[("acme", "repo", cache.key({"x": 1}), SHA)] = "{truncated"
    assert await cache.get("acme", "repo", {"x": 1}, commit=SHA) is None


# ---- get_or_build


async def test_concurrent_misses_of_one_entry_share_one_build(store):
    cache = _cache()
    runs = 0

    async def build() -> dict[str, Any]:
        nonlocal runs
        runs += 1
        for _ in range(5):
            await asyncio.sleep(0)
        return {"rows": [1]}

    got = await asyncio.gather(
        *(cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build) for _ in range(10))
    )
    assert runs == 1
    assert len(store.reads) == 1, "the callers share one table read"
    assert got == [({"rows": [1]}, True)] * 10, "each caller waited on the build"
    assert len({id(g) for g, _ in got}) == 10, "each caller gets its own copy"
    await _written()
    assert len(store.inserts) == 1
    assert cc._RUNNING == {}
    assert await cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build) == (
        {"rows": [1]},
        False,
    )
    assert runs == 1, "a later call is served by the cache"


async def test_a_call_during_a_pending_read_joins_it_and_the_entry_is_built_once(store):
    # A slow read that misses must not leave room for a second call to read, build and
    # finish meanwhile, and then for the first call to build the entry again.
    cache = _cache()
    stall = store.stall = asyncio.Event()
    runs = 0

    async def build() -> dict[str, Any]:
        nonlocal runs
        runs += 1
        return {"rows": [1]}

    def call() -> asyncio.Task[tuple[dict[str, Any], bool]]:
        return asyncio.create_task(
            cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
        )

    first = call()
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(store.reads) == 1, "the first call's read is pending"
    second = call()
    for _ in range(5):
        await asyncio.sleep(0)
    stall.set()
    assert await first == await second == ({"rows": [1]}, True)
    assert runs == 1
    assert len(store.reads) == 1


async def test_a_built_reply_does_not_wait_for_its_table_write(store):
    cache = _cache()
    gate = store.write_gate = asyncio.Event()

    async def build() -> dict[str, Any]:
        return {"v": 1}

    got = cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
    assert await asyncio.wait_for(got, timeout=1) == ({"v": 1}, True)
    assert store.inserts == [], "the write is still pending"
    assert await cache.get("acme", "repo", {"x": 1}, commit=SHA) == {"v": 1}
    gate.set()
    await _written()
    assert len(store.inserts) == 1


async def test_a_built_answer_has_the_shape_a_stored_one_has(store):
    cache = _cache()
    at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    async def build() -> dict[str, Any]:
        return {"as_of": at, "counts": {1: 3}, "pair": ("a", 1)}

    built, _ = await cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
    assert built == {"as_of": str(at), "counts": {"1": 3}, "pair": ["a", 1]}
    stored, _ = await cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
    assert stored == built


async def test_a_failed_build_raises_in_every_waiter_and_the_next_call_builds_again(store):
    cache = _cache()
    runs = 0

    async def failing() -> dict[str, Any]:
        nonlocal runs
        runs += 1
        await asyncio.sleep(0)
        raise RuntimeError("build failed")

    got = await asyncio.gather(
        *(
            cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=failing)
            for _ in range(5)
        ),
        return_exceptions=True,
    )
    assert runs == 1
    assert all(isinstance(g, RuntimeError) for g in got)
    assert store.inserts == []
    assert cc._RUNNING == {}

    async def working() -> dict[str, Any]:
        return {"ok": True}

    assert await cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=working) == (
        {"ok": True},
        True,
    )


async def test_a_cancelled_waiter_does_not_cancel_the_build(store):
    cache = _cache()
    release = asyncio.Event()
    runs = 0

    async def build() -> dict[str, Any]:
        nonlocal runs
        runs += 1
        await release.wait()
        return {"v": 1}

    first = asyncio.create_task(
        cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
    )
    second = asyncio.create_task(
        cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
    )
    for _ in range(5):
        await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second == ({"v": 1}, True)
    assert runs == 1
    await _written()
    assert len(store.inserts) == 1


async def test_a_degraded_build_is_served_with_its_notes_to_every_caller_and_not_stored(store):
    cache = _cache()
    runs = 0

    async def build() -> dict[str, Any]:
        nonlocal runs
        runs += 1
        await asyncio.sleep(0)
        degradations.partial("code_index", "call_graph_skipped")
        return {"rows": [1]}

    async def request() -> tuple[dict[str, Any], list[str], bool]:
        degradations.begin()  # each caller is a request of its own
        got, _ = await cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
        return got, degradations.current(), degradations.keepable()

    answers = await asyncio.gather(*(asyncio.create_task(request()) for _ in range(3)))
    assert runs == 1
    for got, notes, keepable in answers:
        assert got == {"rows": [1]}
        assert notes == ["code_index: call_graph_skipped"]
        assert not keepable, "an outer cache does not keep what holds it either"
    assert store.inserts == []
    assert await cache.get("acme", "repo", {"x": 1}, commit=SHA) is None
    await cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build)
    assert runs == 2, "the next call builds again"


async def test_a_build_marked_unkeepable_is_served_naming_nothing_and_not_stored(store):
    cache = _cache()

    async def moved() -> dict[str, Any]:
        degradations.unkeepable()  # e.g. the graph stamp moved during the build
        return {"v": 1}

    degradations.begin()
    got = await cache.get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=moved)
    assert got == ({"v": 1}, True)
    assert degradations.current() == []
    assert not degradations.keepable()
    assert store.inserts == []


async def test_an_entry_another_replica_stored_is_not_built(store):
    await _cache().put("acme", "repo", {"x": 1}, commit=SHA, payload={"v": 1})

    async def build() -> dict[str, Any]:
        raise AssertionError("built though stored")

    assert await _cache().get_or_build("acme", "repo", {"x": 1}, commit=SHA, build=build) == (
        {"v": 1},
        False,
    )


# ---- the table and its read (clickhouse-local)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _migration() -> list[str]:
    name = next((ROOT / "schemas" / "migrations").glob("*_code_commit_cache.sql")).name
    return migration(name)


@needs_clickhouse
async def test_the_migration_creates_the_table_the_writer_fills(tmp_path: Path):
    ch = KeptCH(tmp_path, *_migration())
    assert COMMIT_CACHE_TABLE in ch.tables
    rows = await ch.query_all(
        "SELECT name FROM system.columns WHERE database = 'loom' AND table = 'code_commit_cache' "
        "AND default_kind = '' ORDER BY position"
    )
    assert tuple(r["name"] for r in rows) == COMMIT_CACHE_COLUMNS


@needs_clickhouse
async def test_the_read_returns_only_the_matching_commit_and_the_newest_row(tmp_path: Path):
    ch = KeptCH(tmp_path, *_migration())
    repo = CommitCacheMixin(ch)  # type: ignore[arg-type]
    # Within the table's TTL: an insert of rows past it is dropped.
    now = datetime.now(UTC).replace(microsecond=0)

    def at(seconds: int) -> str:
        return (now - timedelta(seconds=60 - seconds)).strftime("%Y-%m-%d %H:%M:%S")

    for org, ns, key, commit, payload, created in (
        ("acme", "repo", "commit:diagram:v1:k", SHA, '{"v":"old"}', at(0)),
        ("acme", "repo", "commit:diagram:v1:k", SHA, '{"v":"new"}', at(5)),
        ("acme", "repo", "commit:diagram:v1:k", OTHER, '{"v":"other"}', at(9)),
        ("acme", "else", "commit:diagram:v1:k", SHA, '{"v":"ns"}', at(9)),
    ):
        await ch.insert(
            COMMIT_CACHE_TABLE,
            [
                {
                    "org": org,
                    "namespace": ns,
                    "key": key,
                    "commit": commit,
                    "kind": "diagram",
                    "payload": payload,
                    "created_at": created,
                }
            ],
        )
    assert await repo.commit_cache_row("acme", "repo", "commit:diagram:v1:k", commit=SHA) == (
        '{"v":"new"}'
    )
    assert await repo.commit_cache_row("acme", "repo", "commit:diagram:v1:k", commit=OTHER) == (
        '{"v":"other"}'
    )
    assert await repo.commit_cache_row("acme", "repo", "commit:diagram:v1:x", commit=SHA) is None
    assert await repo.commit_cache_row("acme", "gone", "commit:diagram:v1:k", commit=SHA) is None


@needs_clickhouse
async def test_the_writer_inserts_a_row_the_read_finds(tmp_path: Path):
    ch = KeptCH(tmp_path, *_migration())
    repo = CommitCacheMixin(ch)  # type: ignore[arg-type]
    await repo.insert_commit_cache_row(
        "acme", "repo", "commit:read_count:v1:k", commit=SHA, kind="read_count", payload="{}"
    )
    assert await repo.commit_cache_row("acme", "repo", "commit:read_count:v1:k", commit=SHA) == "{}"
    rows = await ch.query_all(
        f"SELECT {', '.join(COMMIT_CACHE_COLUMNS)}, created_at > now() - 60 AS fresh "
        f"FROM {COMMIT_CACHE_TABLE}"
    )
    assert rows == [
        {
            "org": "acme",
            "namespace": "repo",
            "key": "commit:read_count:v1:k",
            "commit": SHA,
            "kind": "read_count",
            "payload": "{}",
            "fresh": 1,
        }
    ]
