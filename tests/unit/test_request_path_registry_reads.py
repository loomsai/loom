"""The request path's reads of a namespace's traffic class and capture consent: under the
Postgres authority each reads the registry's Postgres head by key and sends no ClickHouse
statement, a class miss fills consent from the same read, a search reads its consent misses
in one statement, and a registry notice drops the entries it names; under ClickHouse-only
each sends its ClickHouse statement and opens no Postgres connection. The SQL itself runs in
tests/integration/test_request_path_registry_pg.py."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import namespace_rows
from server.auth.jwt import AuthInfo
from server.core import grant_cache, pg, registry_snapshots, ttl_cache
from server.core.grant_cache import NAMESPACES
from server.core.ttl_cache import MISS
from server.identity.app import directory, namespace_autoregister
from server.identity.app import traffic_class_registry as reg
from server.observability import capture_consent, genai
from server.operations.base import Role
from server.settings import settings
from tests.unit._registry_seams import Seams, flat, install
from tests.unit.clock_fake import ManualClock

ORG = "acme"
OTHER = "acme-other"

CONSENT = "SELECT capture_generation_io FROM loom.namespaces WHERE org = $1 AND namespace = $2"
CLASS = (
    "SELECT kind, tags, capture_generation_io FROM loom.namespaces "
    "WHERE org = $1 AND namespace = $2"
)
FAN_OUT = (
    "SELECT namespace, capture_generation_io FROM loom.namespaces "
    "WHERE org = $1 AND namespace = ANY($2::text[])"
)
CH_CONSENT = (
    "SELECT capture_generation_io FROM loom.namespaces FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1"
)


def _clear() -> None:
    capture_consent.invalidate()
    reg.forget_all()


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Iterator[Seams]:
    out = install(monkeypatch)
    monkeypatch.setattr(settings, "langfuse_capture_io_level", "query")
    _clear()
    yield out
    _clear()


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)


@pytest.fixture
def clickhouse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """One manual clock for the caches and for the stamp of a read's start."""
    c = ManualClock(t=10_000.0)
    for mod in (ttl_cache, registry_snapshots):
        monkeypatch.setattr(mod, "time", c)
    return c


def _sent(seams: Seams) -> list[str]:
    return [flat(sql) for sql in seams.pg]


def _args(seams: Seams, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """The arguments of each `pg.fetch` from now on."""
    seen: list[tuple[Any, ...]] = []
    inner = seams.fetch

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        seen.append(args)
        return await inner(sql, *args)

    monkeypatch.setattr(pg, "fetch", fetch)
    return seen


def _failing(seams: Seams, monkeypatch: pytest.MonkeyPatch, fragment: str = "") -> None:
    """Each Postgres statement holding `fragment` (every one for '') is recorded, then
    raises; the others answer from the seams."""

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if fragment in sql:
            seams.pg.append(sql)
            raise OSError("postgres unreachable")
        return await seams.fetch(sql, *args)

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        rows = await fetch(sql, *args)
        return rows[0] if rows else None

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg, "fetchrow", fetchrow)


def _consent_cached(org: str, namespace: str) -> bool:
    return capture_consent._cache.get((org, namespace), MISS) is not MISS


# ---------------------------------------------------------------- Postgres: a read by key


@pytest.mark.parametrize(
    ("rows", "level"),
    [
        ([{"capture_generation_io": True}], "all"),
        ([{"capture_generation_io": False}], "off"),
        ([{"capture_generation_io": None}], "query"),
        ([], "query"),
    ],
)
async def test_under_postgres_consent_reads_the_head_row_by_key(
    rows: list[dict[str, Any]], level: str, seams: Seams, postgres: None
) -> None:
    seams.rows = rows
    assert await capture_consent.resolve(ORG, "ns") == level
    assert await capture_consent.level_uncached(ORG, "ns") == level
    assert seams.registry_reads() == []
    assert _sent(seams) == [CONSENT, CONSENT]


@pytest.mark.parametrize(
    ("row", "cls"),
    [
        ({"kind": "memory", "tags": ["traffic_class:interactive"]}, "interactive"),
        ({"kind": "bench", "tags": []}, "bench"),
        ({"kind": "memory", "tags": []}, "production"),
        (None, ""),
    ],
)
async def test_under_postgres_the_class_reads_the_head_row_by_key(
    row: dict[str, Any] | None, cls: str, seams: Seams, postgres: None
) -> None:
    seams.rows = [] if row is None else [{**row, "capture_generation_io": None}]
    assert await reg.registry_class(ORG, "ns") == cls
    assert reg.cached_class(ORG, "ns") == cls
    assert seams.registry_reads() == []
    assert _sent(seams) == [CLASS]


async def test_under_postgres_a_class_miss_fills_consent_from_the_same_read(
    seams: Seams, postgres: None
) -> None:
    seams.rows = [{"kind": "memory", "tags": [], "capture_generation_io": False}]
    assert await reg.registry_class(ORG, "ns") == "production"
    assert await capture_consent.resolve(ORG, "ns") == "off"
    assert _sent(seams) == [CLASS]
    # No row: no class, and consent inherits the operator's level, from the one read too.
    seams.rows = []
    assert await reg.registry_class(ORG, "fresh") == ""
    assert await capture_consent.resolve(ORG, "fresh") == "query"
    assert _sent(seams) == [CLASS, CLASS]
    assert seams.ch == []


async def test_each_entry_of_the_shared_read_lives_its_own_ttl(
    seams: Seams, postgres: None, clock: ManualClock
) -> None:
    seams.rows = [{"kind": "memory", "tags": [], "capture_generation_io": True}]
    started = clock.t
    assert await reg.registry_class(ORG, "ns") == "production"
    clock.t = started + 61
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert _sent(seams) == [CLASS, CONSENT]
    assert reg.cached_class(ORG, "ns") == "production"
    clock.t = started + 301
    assert reg.cached_class(ORG, "ns") is None
    assert await reg.registry_class(ORG, "ns") == "production"
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert _sent(seams) == [CLASS, CONSENT, CLASS]


async def test_consent_kept_by_a_class_read_lives_the_ttl_from_that_reads_start(
    seams: Seams, postgres: None, clock: ManualClock
) -> None:
    seams.rows = [{"kind": "memory", "tags": [], "capture_generation_io": True}]
    started = clock.t
    seams.during_read = lambda: clock.advance(30)
    assert await reg.registry_class(ORG, "ns") == "production"
    seams.during_read = lambda: None
    clock.t = started + 59.9
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert _sent(seams) == [CLASS]
    clock.t = started + 60
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert _sent(seams) == [CLASS, CONSENT]


async def test_a_failed_class_read_leaves_consent_to_its_own_read(
    seams: Seams, postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _failing(seams, monkeypatch, "kind, tags")
    seams.rows = [{"capture_generation_io": True}]
    assert await reg.registry_class(ORG, "ns") == ""
    assert reg.cached_class(ORG, "ns") is None
    assert not _consent_cached(ORG, "ns")
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert _sent(seams) == [CLASS, CONSENT]
    # Both reads fail: consent is off, and kept off for its TTL.
    _failing(seams, monkeypatch)
    assert await reg.registry_class(ORG, "other") == ""
    assert await capture_consent.resolve_or_off(ORG, "other") == "off"
    assert await capture_consent.resolve_or_off(ORG, "other") == "off"
    assert _sent(seams) == [CLASS, CONSENT, CLASS, CONSENT]


async def test_a_notice_naming_the_namespace_drops_its_consent_and_class(
    seams: Seams, postgres: None
) -> None:
    seams.rows = [{"kind": "memory", "tags": [], "capture_generation_io": True}]
    for org in (ORG, OTHER):
        assert await reg.registry_class(org, "ns") == "production"
        assert await capture_consent.resolve(org, "ns") == "all"
    assert _sent(seams) == [CLASS, CLASS]

    grant_cache.generation_heard(ORG, NAMESPACES, 1, "other")
    assert reg.cached_class(ORG, "ns") == "production"
    assert _consent_cached(ORG, "ns")

    grant_cache.generation_heard(ORG, NAMESPACES, 2, "ns")
    assert reg.cached_class(ORG, "ns") is None
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert _sent(seams) == [CLASS, CLASS, CONSENT]
    assert await reg.registry_class(ORG, "ns") == "production"

    # A move that names nothing (a skipped generation) voids every entry of the org.
    grant_cache.generations_read([(ORG, NAMESPACES, 7)])
    assert reg.cached_class(ORG, "ns") is None
    assert not _consent_cached(ORG, "ns")
    assert reg.cached_class(OTHER, "ns") == "production"
    assert _consent_cached(OTHER, "ns")


async def test_a_read_that_heard_a_notice_of_its_org_keeps_nothing(
    seams: Seams, postgres: None
) -> None:
    seams.rows = [{"kind": "memory", "tags": [], "capture_generation_io": True}]
    seams.during_read = lambda: grant_cache._namespace_changed(ORG, "ns")
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert not _consent_cached(ORG, "ns")
    assert await reg.registry_class(ORG, "ns") == "production"
    assert reg.cached_class(ORG, "ns") is None
    assert not _consent_cached(ORG, "ns")
    seams.during_read = lambda: None
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert _sent(seams) == [CONSENT, CLASS, CONSENT]


async def test_under_postgres_an_unreadable_head_reads_consent_off_and_no_class(
    seams: Seams, postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _failing(seams, monkeypatch)
    monkeypatch.setattr(settings, "langfuse_capture_io_level", "all")
    assert await reg.registry_class(ORG, "ns") == ""
    assert reg.cached_class(ORG, "ns") is None
    assert await capture_consent.resolve_or_off(ORG, "ns") == "off"
    assert await capture_consent.resolve_or_off(ORG, "ns") == "off"
    with pytest.raises(OSError):
        await capture_consent.level_uncached(ORG, "ns")
    assert _sent(seams) == [CLASS, CONSENT, CONSENT]
    assert seams.ch == []


def _person() -> AuthInfo:
    return AuthInfo(
        subject="alice@example.com",
        org=ORG,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )


async def test_under_postgres_note_registered_puts_nothing_and_drops_the_entry(
    seams: Seams, postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another process re-tagged the row after this one's write, and this process heard it.
    seams.rows = [{"kind": "memory", "tags": [], "capture_generation_io": None}]
    assert await reg.registry_class(ORG, "ns") == "production"
    seams.rows = [
        {"kind": "memory", "tags": ["traffic_class:interactive"], "capture_generation_io": None}
    ]
    grant_cache.generation_heard(ORG, NAMESPACES, 1, "ns")
    reg.note_registered(ORG, "ns", {"kind": "memory", "tags": []})
    assert reg.cached_class(ORG, "ns") is None
    assert await reg.registry_class(ORG, "ns") == "interactive"
    assert _sent(seams) == [CLASS, CLASS]

    # A first write whose versioned upsert wrote nothing: an explicit row stands.
    async def _not_registered(org: str, namespace: str, ch: Any) -> bool:
        return False

    async def _unused(*args: Any, **kwargs: Any) -> bool:
        return False

    async def _wrote_nothing(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(namespace_autoregister, "_registered", _not_registered)
    monkeypatch.setattr(directory.IdentityDirectory, "in_use", _unused)
    monkeypatch.setattr(namespace_rows, "write", _wrote_nothing)
    namespace_autoregister.forget_all()
    assert await namespace_autoregister.ensure_registered(
        ORG, "ns", auth=_person(), op_name="memory.set", ch=object()
    )
    assert reg.cached_class(ORG, "ns") is None
    assert await reg.registry_class(ORG, "ns") == "interactive"


# ---------------------------------------------------------------- Postgres: a fan-out


async def test_under_postgres_a_fan_out_reads_its_consent_misses_in_one_statement(
    seams: Seams, postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"n{i}" for i in range(34)]
    seams.rows = [{"capture_generation_io": True}]
    assert await capture_consent.resolve(ORG, "n0") == "all"
    args = _args(seams, monkeypatch)
    # n1 has no row; n2 is off.
    seams.rows = [{"namespace": ns, "capture_generation_io": ns != "n2"} for ns in names[2:]]
    assert await capture_consent.resolve_most_restrictive(ORG, names) == "off"
    assert _sent(seams) == [CONSENT, FAN_OUT]
    assert args == [(ORG, names[1:])]
    assert await capture_consent.resolve_most_restrictive(ORG, names) == "off"
    assert _sent(seams) == [CONSENT, FAN_OUT]
    assert await capture_consent.resolve(ORG, "n1") == "query"
    assert await capture_consent.resolve(ORG, "n3") == "all"
    assert seams.ch == []

    # Consent and no answer under the operator's level: the operator's level.
    capture_consent.invalidate()
    seams.rows = [{"namespace": "a", "capture_generation_io": True}]
    seams.rows.append({"namespace": "b", "capture_generation_io": None})
    assert await capture_consent.resolve_most_restrictive(ORG, ["a", "b", "c"]) == "query"


async def test_a_fan_out_read_that_heard_a_notice_keeps_nothing(
    seams: Seams, postgres: None
) -> None:
    seams.rows = [{"namespace": "a", "capture_generation_io": True}]
    seams.during_read = lambda: grant_cache._namespace_changed(ORG, "b")
    assert await capture_consent.resolve_most_restrictive(ORG, ["a", "b"]) == "query"
    assert not _consent_cached(ORG, "a")
    seams.during_read = lambda: None
    assert await capture_consent.resolve_most_restrictive(ORG, ["a", "b"]) == "query"
    assert _sent(seams) == [FAN_OUT, FAN_OUT]
    assert _consent_cached(ORG, "a") and _consent_cached(ORG, "b")


async def test_under_postgres_an_unreadable_fan_out_reads_off(
    seams: Seams, postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _failing(seams, monkeypatch)
    monkeypatch.setattr(settings, "langfuse_capture_io_level", "all")
    assert await capture_consent.resolve_most_restrictive(ORG, ["a", "b"]) == "off"
    # Each miss is kept off for its TTL, as a failed read of one namespace is.
    assert await capture_consent.resolve(ORG, "a") == "off"
    assert await capture_consent.resolve(ORG, "b") == "off"
    assert _sent(seams) == [FAN_OUT]
    genai.set_identity(org=ORG, namespace="c", capture_level="all")
    try:
        await capture_consent.narrow_to(ORG, ["c", "d"])
        assert genai.current_capture_level() == "off"
    finally:
        genai._identity.set(None)
    assert _sent(seams) == [FAN_OUT, FAN_OUT]
    assert seams.ch == []


# ---------------------------------------------------------------- ClickHouse-only


async def test_under_clickhouse_only_each_read_sends_its_statement_and_opens_no_postgres(
    seams: Seams, clickhouse: None
) -> None:
    seams.answers = {"capture_generation_io": [{"capture_generation_io": False}]}
    seams.answers["kind, tags"] = [{"kind": "bench", "tags": []}]
    assert await reg.registry_class(ORG, "ns") == "bench"
    assert seams.ch == [reg.REGISTRY_CLASS_SQL]
    # The class read fills no consent: consent sends its own statement.
    assert await capture_consent.resolve(ORG, "ns") == "off"
    assert [flat(sql) for sql in seams.ch[1:]] == [CH_CONSENT]
    assert await capture_consent.resolve_most_restrictive(ORG, ["ns", "a", "b"]) == "off"
    assert [flat(sql) for sql in seams.ch[1:]] == [CH_CONSENT] * 3
    assert seams.pg == []


async def test_under_clickhouse_only_entries_live_their_ttl(
    seams: Seams, clickhouse: None, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "traffic_class_registry_ttl_seconds", 300)
    seams.answers = {"capture_generation_io": [{"capture_generation_io": True}]}
    seams.answers["kind, tags"] = [{"kind": "memory", "tags": []}]
    started = clock.t
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert await reg.registry_class(ORG, "ns") == "production"
    clock.t = started + 59.9
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert len(seams.ch) == 2
    clock.t = started + 60
    assert await capture_consent.resolve(ORG, "ns") == "all"
    assert len(seams.ch) == 3
    clock.t = started + 299.9
    assert reg.cached_class(ORG, "ns") == "production"
    clock.t = started + 300
    assert reg.cached_class(ORG, "ns") is None

    capture_consent.invalidate(ORG, "ns")
    assert not _consent_cached(ORG, "ns")
    assert await capture_consent.resolve(ORG, "ns") == "all"
    capture_consent.invalidate()
    assert not _consent_cached(ORG, "ns")
    reg.note_registered(ORG, "ns", {"kind": "bench", "tags": []})
    assert reg.cached_class(ORG, "ns") == "bench"
    reg.forget_all()
    assert reg.cached_class(ORG, "ns") is None
    assert seams.pg == []
