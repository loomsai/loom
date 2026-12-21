"""A namespace's memory types in their Postgres table (`server.core.pg_namespace_types`), on
a database of the test's own (LOOM_PG_DSN) with the test ClickHouse (LOOM_CH_*):
`namespace.register`'s write commits the types with the namespace's row, the type reads, the
conflict threshold and a new row's expiry answer from Postgres, a memory.set whose type read
fails answers 503 and commits no row, a type Postgres cannot store rolls the namespace's row
back, a restore, an export and an import carry the types through Postgres, the upgrade's
copy takes ClickHouse's rows but those of an org deleting, a type with a NUL among them, and
none of these paths sends a ClickHouse statement naming the table."""

from __future__ import annotations

import asyncio
import gzip
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from server import boot
from server.cli import instance_export, instance_import
from server.cli.instance_bundle import BundleWriter
from server.cli.instance_plan import NsDecision
from server.core import (
    boot_copies,
    ch,
    grant_cache,
    mode_steps,
    pg,
    pg_mirrors,
    pg_namespace_types,
    pg_registry,
)
from server.core.ch import CHClient, query_tag
from server.core.errors import ValidationError
from server.erasure.domain.scopes import Unfinished
from server.identity.app import namespace, namespace_snapshot
from server.memory.app import conflicts, namespace_types, write
from server.memory.app.namespace_types import TypeConfig
from server.memory.domain.conflicts import WriteConfig
from server.settings import settings
from tests.integration._in_process import stores
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

_SYNC = {"async_insert": 0, "wait_for_async_insert": 1}
_AT = datetime(2026, 1, 2, 3, 4, 5)


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        # The database has no sender: a write owes its delivery and does not wait for it.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        grant_cache.clear()
        try:
            yield target
        finally:
            grant_cache.clear()
            await pg.close_pool()


@pytest.fixture
async def client(dsn: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    conn = CHClient()
    await conn.connect()
    monkeypatch.setattr(ch, "get_client", lambda: conn)
    try:
        yield conn
    finally:
        await conn.disconnect()


async def _fetch(dsn: str, sql: str, *args: object) -> list[dict[str, Any]]:
    conn = await asyncpg.connect(dsn)
    try:
        return [dict(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


async def _types(dsn: str, org: str, ns: str) -> list[dict[str, Any]]:
    return await _fetch(
        dsn,
        "SELECT * FROM loom.namespace_types WHERE org = $1 AND namespace = $2 ORDER BY memory_type",
        org,
        ns,
    )


async def _statements(client: CHClient, tag: str) -> list[dict[str, Any]]:
    await client.execute("SYSTEM FLUSH LOGS query_log")
    return await client.query_all(
        "SELECT query, tables FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' AND log_comment = {tag:String}",
        params={"tag": tag},
    )


def _type(org: str, ns: str, mt: str, **over: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "memory_type": mt,
        "retention_days": 30,
        "dedup_threshold": 0.5,
        "hot_quota": 2,
        "conflict_policy": "newest_wins",
        "created_at": _AT,
        "updated_at": _AT,
        **over,
    }


def _stored(row: dict[str, Any]) -> dict[str, Any]:
    """A written row as Postgres reads it back."""
    return {**row, "created_at": _AT.replace(tzinfo=UTC), "updated_at": _AT.replace(tzinfo=UTC)}


def _done(cfg: WriteConfig) -> asyncio.Future[WriteConfig]:
    task: asyncio.Future[WriteConfig] = asyncio.get_running_loop().create_future()
    task.set_result(cfg)
    return task


async def test_register_commits_the_types_and_every_read_answers_from_postgres(
    dsn: str, client: CHClient
) -> None:
    org = unique_org("types")
    fact = _type(org, "team", "fact")
    note = _type(org, "team", "note", retention_days=0, dedup_threshold=None, conflict_policy="")
    tag = f"it.namespace_types.{uuid.uuid4().hex}"
    with query_tag(tag):
        async with pg_registry.landing():
            row = {"org": org, "namespace": "team"}
            await namespace._write_registered(client, org, row, [fact, note], rule_changed=False)
        assert await namespace_types.get_type_config(org, "team", "fact") == TypeConfig(
            retention_days=30, dedup_threshold=0.5, hot_quota=2, conflict_policy="newest_wins"
        )
        listed = await namespace_types.list_type_configs(org, "team")
        assert [t["memory_type"] for t in listed] == ["fact", "note"]
        assert listed[1]["dedup_threshold"] is None
        # The type's dedup threshold before the namespace's, as memory.set resolves it.
        ns_row = {"conflict_threshold": 0.9}
        assert await conflicts._resolve_threshold(org, "team", "fact", ns_row=ns_row) == 0.5
        assert await conflicts._resolve_threshold(org, "team", "note", ns_row=ns_row) == 0.9
        new_row = SimpleNamespace(org=org, namespace="team", clear_expiry=False, ttl_seconds=None)
        expires = await write._set_expiry(new_row, None, _done(WriteConfig()), "fact")
        assert expires is not None
        assert timedelta(days=29) < expires - datetime.now(UTC) <= timedelta(days=30)
        await client.query_one("SELECT 1 AS one")  # the tag reaches the log
    assert await _types(dsn, org, "team") == [_stored(fact), _stored(note)]
    assert await _fetch(dsn, "SELECT 1 FROM loom.namespaces WHERE org = $1", org)

    # A register again replaces the type whole.
    again = _type(org, "team", "fact", retention_days=7, conflict_policy="")
    await namespace._write_registered(client, org, row, [again], rule_changed=False)
    assert (await _types(dsn, org, "team"))[0] == _stored(again)
    sent = await _statements(client, tag)
    assert sent and not [r for r in sent if "loom.namespace_types" in r["tables"]], sent


async def test_a_memory_set_whose_type_read_fails_answers_503_and_commits_no_row(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new row takes its expiry from its type: with the type unread the whole memory.set
    answers 503 OVERLOADED, and Postgres holds no row of it. Its ClickHouse reads answer,
    through this process's client as a server's, so only the type read stops it."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import after_write
    from server.memory.app.write import handle_memory_set

    async def busy(*args: Any) -> Any:
        raise pg.PgPoolBusyError("every pooled Postgres connection of this process is in use")

    org = unique_org("types-busy")
    monkeypatch.setattr(pg_namespace_types, "row", busy)
    written = MemorySetInput(
        org=org,
        namespace="team",
        agent="a",
        memory_key="k",
        memory_type="fact",
        value="the deploy window is friday",
    )
    async with stores():
        try:
            with pytest.raises(pg.PgPoolBusyError) as e:
                await handle_memory_set(written)
        finally:
            await after_write.drain(timeout_s=60)
    assert (e.value.status_code, e.value.code) == (503, "OVERLOADED")
    for table in ("memory_current", "memory_journal"):
        assert not await _fetch(dsn, f"SELECT 1 FROM loom.{table} WHERE org = $1", org), table


async def test_a_type_postgres_cannot_store_rolls_the_namespace_row_back(
    dsn: str, client: CHClient
) -> None:
    org = unique_org("types-bad")
    with pytest.raises(ValidationError):
        await namespace._write_registered(
            client,
            org,
            {"org": org, "namespace": "team"},
            [_type(org, "team", "fact"), _type(org, "team", "bad\x00")],
            rule_changed=False,
        )
    assert not await _fetch(dsn, "SELECT 1 FROM loom.namespaces WHERE org = $1", org)
    assert await _types(dsn, org, "team") == []


async def test_a_restore_an_export_and_an_import_carry_the_types_through_postgres(
    dsn: str, client: CHClient, tmp_path: Path
) -> None:
    org, target = unique_org("types-src"), unique_org("types-dst")
    tag = f"it.namespace_types.carry.{uuid.uuid4().hex}"
    restore = SimpleNamespace(
        org=org,
        target_namespace="team",
        payload=SimpleNamespace(
            types=[
                SimpleNamespace(**{**_type(org, "x", "fact"), "conflict_policy": None}),
                SimpleNamespace(**_type(org, "x", "note", dedup_threshold=None)),
            ]
        ),
    )
    with query_tag(tag):
        await namespace_snapshot._restore_types(client, restore, _AT)
        restored = await _types(dsn, org, "team")
        assert restored == [
            _stored(_type(org, "team", "fact", conflict_policy="")),
            _stored(_type(org, "team", "note", dedup_threshold=None)),
        ]

        # The export reads the tables a first boot copied, its steps recorded as passed.
        await _fetch(
            dsn,
            "INSERT INTO loom.mode_step_passes (step, passed_at) SELECT unnest($1::text[]), now()",
            list(boot.MODE_STEPS),
        )
        bundle = tmp_path / "bundle"
        async with BundleWriter(bundle) as w:
            pairs = {org: ["team"]}
            await instance_export._identity_sections(w, client, [org], pairs, pairs)
        with gzip.open(bundle / "namespace_types.jsonl.gz", "rt") as fh:
            exported = [json.loads(line) for line in fh]
        assert [r["memory_type"] for r in exported] == ["fact", "note"]
        assert exported[0]["created_at"] == _AT.isoformat()  # naive UTC, as ClickHouse's

        held = _type(target, "landed", "note", retention_days=1)
        await pg_namespace_types.write([held])
        run: Any = SimpleNamespace(
            ch=client,
            bundle=SimpleNamespace(
                records=lambda t: iter(exported if t == "namespace_types" else [])
            ),
            types={},
            subject=lambda o, s: s,
            count=lambda *_: None,
        )
        await instance_import._carry(run, NsDecision(org, "team", target, "landed", "create"))
        await client.query_one("SELECT 1 AS one")
    landed = await _types(dsn, target, "landed")
    # The type the target held stays as it was; the other lands with the source's values.
    assert landed == [
        {**restored[0], "org": target, "namespace": "landed"},
        _stored(held),
    ]
    sent = await _statements(client, tag)
    assert sent and not [r for r in sent if "loom.namespace_types" in r["tables"]], sent


async def test_the_copy_takes_the_clickhouse_rows_but_those_of_an_org_deleting(
    dsn: str, client: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One stored row a page, so each row's key is a stored cursor.
    monkeypatch.setattr(boot_copies, "PAGE", 1)
    # The deleting org sorts first: walk ends its partition on an empty page, and the copy
    # reaches the kept org only past that page.
    leaving, kept = unique_org("types-deleting"), unique_org("types-kept")
    rows = [_type(org, "team", "fact") for org in (kept, leaving)]
    rows.append(_type(kept, "team", "note", dedup_threshold=None, conflict_policy=""))
    # A type ClickHouse-only registered with a NUL, which a jsonb cursor cannot hold raw.
    rows.append(_type(kept, "team", "odd\x00"))
    await client.insert("loom.namespace_types", rows, settings=_SYNC)
    await _fetch(
        dsn,
        "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)",
        leaving,
    )
    try:
        # Tagged as the boot tags the step, the one sender the moved-table check lets read
        # the ClickHouse table once the step passed (tests/integration/_moved_tables.py).
        with query_tag(f"boot.{boot.COPY_TYPES}"):
            step = boot.MODE_STEPS[boot.COPY_TYPES](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_TYPES, step) >= 3
            odd = _stored({**rows[3], "memory_type": "odd\ufffd"})
            assert await _types(dsn, kept, "team") == [_stored(rows[0]), _stored(rows[2]), odd]
            assert await _types(dsn, leaving, "team") == []
            # A second boot finds the step passed.
            again = boot.MODE_STEPS[boot.COPY_TYPES](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_TYPES, again) == 0
        assert (await namespace_types.get_type_config(kept, "team", "fact")).retention_days == 30
    finally:
        await client.execute(
            "DELETE FROM loom.namespace_types WHERE org IN {orgs:Array(String)}",
            params={"orgs": [kept, leaving]},
        )
