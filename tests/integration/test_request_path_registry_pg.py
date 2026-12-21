"""The request path's reads of a namespace's traffic class and capture consent under the
Postgres authority, on a database of the test's own (LOOM_PG_DSN) and no ClickHouse: each
answers from the registry's Postgres head by key, a cold class read fills consent from the
same statement, a search reads its consent misses in one statement on the primary key,
neither waits for an owed mirror delivery, and under a verified listener a change another
process announces reaches the cached answers by name."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import asyncpg
import pytest

from server.auth.jwt import AuthInfo
from server.core import grant_cache, pg, pg_generations, pg_listen, pg_mirrors, pg_registry
from server.core.grant_cache import NAMESPACES
from server.identity.app import traffic_class_registry as reg
from server.observability import capture_consent
from server.observability.traffic_class import SOURCE_CLAIM, SOURCE_NAMESPACE
from server.operations.base import Role
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._pg_plans import Statement, plan_nodes, record_statements

pytestmark = pytest.mark.asyncio

ORG = "request-path-registry"

ROWS: list[dict[str, Any]] = [
    {"org": ORG, "namespace": "consented", "capture_generation_io": True},
    {"org": ORG, "namespace": "declined", "capture_generation_io": False},
    {"org": ORG, "namespace": "undecided"},
    {"org": ORG, "namespace": "tagged", "tags": ["traffic_class:interactive"]},
    {"org": ORG, "namespace": "kcurve-0", "kind": "bench"},
]
# The fan-out's names: 34, the first 30 with a row cycling through true, false and unset,
# and 4 with no row.
FAN_OUT = [f"fan-{i}" for i in range(34)]
FAN_OUT_ROWS = [
    {"org": ORG, "namespace": ns, **({} if i % 3 == 2 else {"capture_generation_io": i % 3 == 0})}
    for i, ns in enumerate(FAN_OUT[:30])
]


def _clear() -> None:
    grant_cache.clear()
    capture_consent.invalidate()
    reg.forget_all()


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "langfuse_capture_io_level", "query")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        # The database has no sender: each write owes its delivery and does not wait for it.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        _clear()
        try:
            await pg_registry.write([*ROWS, *FAN_OUT_ROWS])
            yield target
        finally:
            _clear()
            await pg.close_pool()


@pytest.fixture
async def conn(dsn: str) -> AsyncIterator[Any]:
    c = await asyncpg.connect(dsn)
    try:
        await pg.init_connection(c)
        yield c
    finally:
        await c.close()


def _person(traffic_class: str = "") -> AuthInfo:
    return AuthInfo(
        subject="alice@example.com",
        org=ORG,
        namespaces=("consented",),
        roles=(Role.VIEWER,),
        is_service_account=False,
        traffic_class=traffic_class,
    )


async def test_each_read_answers_from_the_head(dsn: str) -> None:
    for ns, level in [
        ("consented", "all"),
        ("declined", "off"),
        ("undecided", "query"),
        ("nobody", "query"),
    ]:
        assert await capture_consent.resolve(ORG, ns) == level, ns
        assert await capture_consent.level_uncached(ORG, ns) == level, ns
    for ns, cls in [
        ("tagged", "interactive"),
        ("kcurve-0", "bench"),
        ("consented", "production"),
        ("nobody", ""),
    ]:
        assert await reg.registry_class(ORG, ns) == cls, ns


async def test_a_cold_class_read_answers_consent_from_the_same_statement(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_statements(conn, monkeypatch)
    assert await reg.classify(_person(), ORG, "consented", {}) == ("production", SOURCE_NAMESPACE)
    assert await capture_consent.resolve(ORG, "consented") == "all"
    assert len(sent) == 1, sent
    assert "capture_generation_io" in sent[0][0] and "kind" in sent[0][0]
    # A claim settles the class without a read, so consent reads on its own.
    claimed = _person("production")
    assert await reg.classify(claimed, ORG, "declined", {}) == ("production", SOURCE_CLAIM)
    assert await capture_consent.resolve(ORG, "declined") == "off"
    assert len(sent) == 2, sent


async def test_an_owed_mirror_delivery_does_not_hold_either_read(dsn: str) -> None:
    # The fixture's writes owe their deliveries, which a mirror read would wait for.
    owed = await pg.fetchval("SELECT count(*) FROM loom.mirror_deliveries WHERE org = $1", ORG)
    assert owed > 0
    started = time.monotonic()
    assert await reg.registry_class(ORG, "tagged") == "interactive"
    assert await capture_consent.resolve(ORG, "declined") == "off"
    assert time.monotonic() - started < 0.1


async def test_a_fan_out_reads_its_misses_in_one_statement_on_the_primary_key(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Enough rows of other orgs that a scan of the table costs more than the key's probes.
    await conn.execute(
        "INSERT INTO loom.namespaces (org, namespace) "
        "SELECT 'filler-' || (g % 500), 'ns-' || g FROM generate_series(1, 20000) g"
    )
    await conn.execute("ANALYZE loom.namespaces")
    sent = record_statements(conn, monkeypatch)
    # fan-2 is undecided and fan-1 declined: the call is off.
    assert await capture_consent.resolve_most_restrictive(ORG, FAN_OUT) == "off"
    assert len(sent) == 1, sent
    assert await capture_consent.resolve(ORG, "fan-0") == "all"
    assert await capture_consent.resolve(ORG, "fan-2") == "query"
    assert await capture_consent.resolve(ORG, "fan-33") == "query"
    assert len(sent) == 1, sent
    statement: Statement = (sent[0][0], (sent[0][1][0], list(sent[0][1][1])))
    for plan in ("force_custom_plan", "force_generic_plan"):
        nodes = await plan_nodes(conn, statement, plan)
        assert not [n for n in nodes if n["Node Type"] == "Seq Scan"], (plan, nodes)
        assert {n.get("Index Name") for n in nodes} & {"namespaces_pkey"}, (plan, nodes)


@pytest.fixture
async def listener(
    dsn: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[None]:
    """The process's listener, verified, polling only every 30 s: a change seen sooner was
    heard from its notice."""
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 30.0)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 60.0)
    caplog.set_level(logging.INFO, logger=pg_listen.__name__)
    await pg_listen.poll()
    task = pg_listen.start()
    try:
        await _until(
            lambda: any(r.getMessage() == "cache generations: listening" for r in caplog.records)
        )
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def _change_elsewhere(
    dsn: str, consent: bool | None, tags: list[str], *, named: bool
) -> None:
    """What another process's write does: change the row and bump the org's generation in
    one transaction, then announce it, naming the row or not."""
    c = await asyncpg.connect(dsn)
    try:
        async with c.transaction():
            await c.execute(
                "UPDATE loom.namespaces SET capture_generation_io = $2, tags = $3 "
                "WHERE org = $1 AND namespace = 'consented'",
                ORG,
                consent,
                tags,
            )
            (notice,) = await pg_generations.bump(
                c, ORG, [NAMESPACES], "consented" if named else ""
            )
        await c.execute("SELECT pg_notify($1, $2)", pg_generations.CHANNEL, notice)
    finally:
        await c.close()


async def _served() -> tuple[str, str]:
    return (
        await capture_consent.resolve(ORG, "consented"),
        await reg.registry_class(ORG, "consented"),
    )


async def _wait_served(expected: tuple[str, str]) -> None:
    deadline = time.monotonic() + 5
    while await _served() != expected:
        assert time.monotonic() < deadline, await _served()
        await asyncio.sleep(0.05)


async def test_a_change_another_process_announces_reaches_the_cached_answers(
    dsn: str, listener: None
) -> None:
    assert await _served() == ("all", "production")
    await _change_elsewhere(dsn, False, ["traffic_class:interactive"], named=True)
    await _wait_served(("off", "interactive"))
    # A move that names no row drops every answer kept for the org.
    await _change_elsewhere(dsn, True, [], named=False)
    await _wait_served(("all", "production"))
