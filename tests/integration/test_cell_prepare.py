"""`loom cell prepare` (server/cli/cell_prepare.py) against a real Postgres and ClickHouse,
with the router and the cell's probe listener served in process: the first cell
registers, its rows are written from the router's answer and read back, the nonces are
gone, and a rerun writes nothing; processes that disagree write no cell row (a missing
heartbeat or another `LOOM_CELL` registers nothing either), nor does a process that writes
the ClickHouse with no cell row in the cell's Postgres, which restore refuses too, and
attach's rescan watch counts such a process however briefly it ran. The cell's Postgres and
the directory are databases of the test's own (a `first` row is never deleted); the live
processes are narrowed to the test's own, and the provider participants read a table of the
test's own, since the integration server writes the same ClickHouse. Needs LOOM_PG_DSN,
LOOM_ROUTER_PG_DSN and LOOM_CH_HOST."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.cli import cell as cell_cli
from server.cli import (
    cell_attach_beats,
    cell_control,
    cell_participants,
    cell_prepare,
    cell_restore_stores,
)
from server.core import (
    cell,
    cell_probe,
    deployment_config,
    instances,
    pg,
    provider_process,
    retirement,
)
from server.core.ch import get_client
from server.core.leases import LOCK_TABLE
from server.core.provider_process import process_identity
from server.core.schema import pg_migrate
from server.insights.store import provider_participants
from server.router import app as router_app
from server.router import directory
from server.settings import settings
from tests.integration._pg_database import create_database, drop_database

OPERATOR = "lco_" + "1" * 128
CREDENTIAL_SHA = hashlib.sha256(b"lcr_eu-1").hexdigest()


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch):
    cell_dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    router_dsn = os.environ.get("LOOM_ROUTER_PG_DSN") or pytest.skip("LOOM_ROUTER_PG_DSN not set")
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    cell_db, own_cell = await create_database(cell_dsn)
    router_db, own_router = await create_database(router_dsn)
    deployment = f"dep-{uuid.uuid4().hex[:8]}"
    for name, value in {
        "cell": "eu-1",
        "storage_authority": "postgres",
        "pg_dsn": own_cell,
        "document_s3_bucket": "",
        "router_pg_dsn": own_router,
        "router_shared_host": "loom.example",
        "router_upstream_probe_url": "http://listener.internal:7790",
        "router_upstream_url": "http://upstream.internal:7777",
        "router_operator_sha256": hashlib.sha256(OPERATOR.encode()).hexdigest(),
        "router_operator_token": OPERATOR,
    }.items():
        monkeypatch.setattr(settings, name, value)
    # A pool an earlier file left open would still point at the shared database.
    await pg.close_pool()
    monkeypatch.setattr(directory, "_pool", None)
    ch = get_client()
    participants = f"loom.it_participants_{uuid.uuid4().hex}"
    try:
        await ch.connect()
        await ch.execute(f"CREATE TABLE {participants} AS {provider_participants.TABLE}")
        monkeypatch.setattr(
            provider_participants,
            "_RECENT_SQL",
            provider_participants._RECENT_SQL.replace(provider_participants.TABLE, participants),
        )
        monkeypatch.setattr(provider_participants, "TABLE", participants)
        await pg_migrate.migrate()
        await pg.execute(
            "INSERT INTO loom.authority (authority, epoch, deployment_id) VALUES ('postgres', 1, $1)",
            deployment,
        )
        await directory.migrate()
        cell.set_deployment_id(deployment)
        live = [instances.instance_id()]
        monkeypatch.setattr(
            instances,
            "read_live",
            _live(live),
        )
        # The first cell's processes run without LOOM_CELL until attach.
        await _beat({**instances.cell_row(), "cell": ""})
        yield ch, live
    finally:
        cell.set_deployment_id("")
        await ch.execute(f"DROP TABLE IF EXISTS {participants}")
        await ch.disconnect()
        await pg.close_pool()
        await directory.close()
        await drop_database(cell_dsn, cell_db)
        await drop_database(router_dsn, router_db)


async def _beat(row: dict[str, Any]) -> None:
    """A process's cell row in the cell's Postgres, as its beat writes it; the row goes
    with the test's database."""
    await pg.execute(
        instances._UPSERT_CELL,
        row["instance_id"],
        row["cell"],
        row["tenancy_mode"],
        row["fingerprint"],
    )


def _live(ids: list[str]) -> Any:
    async def read_live(_ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        keys_fp = deployment_config.fingerprints(settings)["keys_fp"]
        return [{"instance_id": i, "keys_fp": keys_fp} for i in ids]

    return read_live


def _args(**over: Any) -> argparse.Namespace:
    fields = {
        "cell": "eu-1",
        "host": "LOOM.example",
        "credential_sha256": CREDENTIAL_SHA,
        "probe_url": "",
        "upstream_url": None,
        "wait": 0,
        "router": "http://127.0.0.1:7900",
    }
    return argparse.Namespace(**{**fields, **over})


async def _prepare(ch: Any, args: argparse.Namespace, transport: Any) -> int:
    router = cell_cli.operator_router(args)
    assert isinstance(router, httpx.URL)
    return await cell_prepare.prepare(ch, args, router, transport)


class _CellPorts(httpx.AsyncBaseTransport):
    """The cell as the router reaches it: the upstream's main port (:7777) answers what
    `GET /v1/health/deployment` does there, any other port is the probe listener."""

    def __init__(self) -> None:
        self.listener = httpx.ASGITransport(app=cell_probe.listener_app())

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.port == 7777:
            return httpx.Response(200, json=cell_probe.answer())
        return await self.listener.handle_async_request(request)


def _router_transport() -> httpx.ASGITransport:
    router = router_app.Router(probe_transport=_CellPorts())
    return httpx.ASGITransport(app=router_app.build_app(router))


async def _cell_rows() -> dict[str, Any]:
    first = await pg.fetchrow("SELECT is_first, cell FROM loom.cell_first")
    own = await pg.fetchrow("SELECT current_fp, next_fp FROM loom.cell_self")
    return {
        "first": None if first is None else (first["is_first"], first["cell"]),
        "mode": await pg.fetchval("SELECT mode FROM loom.tenancy_mode"),
        "current": None if own is None else own["current_fp"],
        "next": None if own is None else own["next_fp"],
    }


async def _nonces_left(ch: Any) -> tuple[int, Any]:
    in_pg = await pg.fetchval("SELECT count(*) FROM loom.cell_probe")
    in_ch = await ch.query_one(
        f"SELECT count() AS n FROM {LOCK_TABLE} WHERE name = {{name:String}}",
        {"name": cell_probe.NONCE_NAME},
    )
    return int(in_pg), int(in_ch["n"])


@pytest.mark.asyncio
async def test_the_first_cell_registers_and_writes_its_rows_once(stores, capsys) -> None:
    ch, _live_ids = stores
    assert await _prepare(ch, _args(), _router_transport()) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == {
        "cell": "eu-1",
        "is_first": True,
        "state": "attaching",
        "mode": "recording",
        "registered": True,
        "rows_written": ["first", "mode", "own"],
    }
    reported = cell.as_value(cell.mine())
    assert await _cell_rows() == {
        "first": (True, "eu-1"),
        "mode": "recording",
        "current": reported,
        "next": None,
    }
    assert await _nonces_left(ch) == (0, 0)
    row = await directory.first_cell_named("eu-1")
    assert row is not None and (row.host, row.state, row.credential_sha256) == (
        "loom.example",
        "attaching",
        CREDENTIAL_SHA,
    )
    assert row.deployment_id == cell.deployment_id()
    # A rerun answers the same row and writes nothing.
    assert await _prepare(ch, _args(), _router_transport()) == 0
    again = json.loads(capsys.readouterr().out)
    assert (again["registered"], again["rows_written"]) == (False, [])
    assert await _cell_rows() == {
        "first": (True, "eu-1"),
        "mode": "recording",
        "current": reported,
        "next": None,
    }
    # Before attach the own row stands: a process on neither its current nor its next
    # (a configuration rolled out without `loom cell update`) is refused, nothing written.
    drifted = cell.as_value({**cell.mine(), "oidc_client_id": "drifted"})
    await _beat({**instances.cell_row(), "fingerprint": json.dumps(drifted, sort_keys=True)})
    with pytest.raises(cell_prepare.Refused, match="neither this cell's own row's current"):
        await _prepare(ch, _args(), _router_transport())
    assert (await _cell_rows())["current"] == reported
    await _beat(instances.cell_row())
    # Once attach wrote the cell's fingerprint to the directory, a rerun writes the own row
    # from it, overwriting one that differs.
    import asyncpg

    router_db = await asyncpg.connect(settings.router_pg_dsn)
    try:
        await router_db.execute(
            "UPDATE loom_router.cells SET current_fp = $2 WHERE cell = $1",
            "eu-1",
            json.dumps(reported),
        )
    finally:
        await router_db.close()
    stale = cell.as_value({**cell.mine(), "oidc_client_id": "stale"})
    await pg.execute("UPDATE loom.cell_self SET current_fp = $1", stale)
    assert await _prepare(ch, _args(), _router_transport()) == 0
    attached = json.loads(capsys.readouterr().out)
    assert attached["rows_written"] == ["own"]
    assert (await _cell_rows())["current"] == reported


@pytest.mark.asyncio
async def test_processes_that_disagree_write_no_row(stores) -> None:
    ch, live_ids = stores
    other = instances.instance_id() + "-other"
    live_ids.append(other)
    # A live process with no heartbeat row, or one with another LOOM_CELL, is refused
    # before anything is written.
    with pytest.raises(cell_prepare.Refused, match="no readable heartbeat row"):
        await _prepare(ch, _args(), _router_transport())
    theirs = {**instances.cell_row(), "instance_id": other}
    await _beat({**theirs, "cell": "eu-2"})
    with pytest.raises(cell_prepare.Refused, match="another LOOM_CELL"):
        await _prepare(ch, _args(), _router_transport())
    assert await directory.first_cell() is None
    # Processes on different configurations: whether they may differ is the directory's
    # to say (after attach, a rollout runs `current` and `next`), so the cell registers and
    # no row is written until they agree; a rerun then finishes.
    fields = {**cell.mine(), "oidc_client_id": "another-client"}
    await _beat({**theirs, "fingerprint": json.dumps(cell.as_value(fields), sort_keys=True)})
    with pytest.raises(cell_prepare.Refused, match="different configurations"):
        await _prepare(ch, _args(), _router_transport())
    assert await _cell_rows() == {"first": None, "mode": None, "current": None, "next": None}
    assert await _nonces_left(ch) == (0, 0)
    assert await directory.first_cell() is not None
    live_ids.remove(other)
    assert await _prepare(ch, _args(), _router_transport()) == 0
    assert (await _cell_rows())["first"] == (True, "eu-1")


@pytest.mark.asyncio
async def test_stores_with_another_cells_state_are_refused_before_registering(stores) -> None:
    ch, _live_ids = stores
    # A mode row with no `first` row: written by no prepare of this directory.
    await pg.execute("INSERT INTO loom.tenancy_mode (mode) VALUES ('enforced')")
    with pytest.raises(cell_prepare.Refused, match="another cell's state"):
        await _prepare(ch, _args(), _router_transport())
    assert await directory.first_cell() is None
    assert await _cell_rows() == {"first": None, "mode": "enforced", "current": None, "next": None}
    assert await _nonces_left(ch) == (0, 0)


@pytest.mark.asyncio
async def test_a_later_cell_registers_after_the_first_as_enforced(
    stores, monkeypatch, capsys
) -> None:
    import asyncpg

    ch, live_ids = stores
    transport = _router_transport()
    assert await _prepare(ch, _args(), transport) == 0
    capsys.readouterr()
    # The later cell's own Postgres, deployment and LOOM_CELL; its processes beat with it.
    cell_dsn = os.environ["LOOM_PG_DSN"]
    later_db, later_dsn = await create_database(cell_dsn)
    try:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", later_dsn)
        monkeypatch.setattr(settings, "cell", "eu-2")
        monkeypatch.setattr(settings, "public_base_url", "https://eu-2.loom.example")
        monkeypatch.setattr(settings, "oauth_issuer", "https://eu-2.loom.example")
        await pg_migrate.migrate()
        later_id = f"dep-{uuid.uuid4().hex[:8]}"
        await pg.execute(
            "INSERT INTO loom.authority (authority, epoch, deployment_id) VALUES ('postgres', 1, $1)",
            later_id,
        )
        cell.set_deployment_id(later_id)
        await _beat(instances.cell_row())
        sha = hashlib.sha256(b"lcr_eu-2").hexdigest()
        args = _args(
            cell="eu-2",
            host="eu-2.loom.example",
            credential_sha256=sha,
            probe_url="http://eu-2.internal:7790",
            upstream_url="http://eu-2.internal:7777",
        )
        # A live process without its LOOM_CELL: a later cell runs with it from its first
        # boot, so the router registers nothing.
        unset = instances.instance_id() + "-unset"
        live_ids.append(unset)
        await _beat({**instances.cell_row(), "instance_id": unset, "cell": ""})
        with pytest.raises(cell_prepare.Refused, match="without its LOOM_CELL"):
            await _prepare(ch, args, transport)
        cells, _aliases = await directory.routing()
        assert [c["cell"] for c in cells] == ["eu-1"]
        assert await _cell_rows() == {"first": None, "mode": None, "current": None, "next": None}
        live_ids.remove(unset)
        # A later cell registers only once the first cell's attach is done.
        with pytest.raises(cell_prepare.Refused, match="is not serving yet"):
            await _prepare(ch, args, transport)
        assert [c["cell"] for c in (await directory.routing())[0]] == ["eu-1"]
        router_db = await asyncpg.connect(settings.router_pg_dsn)
        try:
            await router_db.execute(
                "UPDATE loom_router.cells SET state = 'serving' WHERE cell = 'eu-1'"
            )
        finally:
            await router_db.close()
        assert await _prepare(ch, args, transport) == 0
        printed = json.loads(capsys.readouterr().out)
        assert (printed["is_first"], printed["mode"], printed["rows_written"]) == (
            False,
            "enforced",
            ["first", "mode", "own"],
        )
        assert await _cell_rows() == {
            "first": (False, "eu-2"),
            "mode": "enforced",
            "current": cell.as_value(cell.mine()),
            "next": None,
        }
        assert await _nonces_left(ch) == (0, 0)
        prepared = await cell_control.request(
            cell_cli.operator_router(args), args.cell, transport, "", method="GET"
        )
        local = await _cell_rows()
        assert (prepared["current_fp"], prepared["next_fp"]) == (
            local["current"],
            local["next"],
        )
    finally:
        await pg.close_pool()
        await drop_database(cell_dsn, later_db)


@pytest.mark.asyncio
async def test_a_run_deletes_only_its_own_nonces(stores) -> None:
    """Another run that started meanwhile replaced them, and its probe still needs them."""
    ch, _live_ids = stores
    mine, theirs = cell_prepare.new_nonces(), cell_prepare.new_nonces()
    await cell_prepare.write_nonces(ch, mine)
    await cell_prepare.write_nonces(ch, theirs)
    await cell_prepare.delete_nonces(ch, mine)
    assert await cell_probe.nonces() == {**theirs, "bucket": None}
    await cell_prepare.delete_nonces(ch, theirs)
    assert await _nonces_left(ch) == (0, 0)


async def _participant(
    ch: Any, identity: uuid.UUID, state: str = "running", *, beat: datetime | None = None
) -> None:
    """A provider participant's row as its heartbeat or its retirement writes it, in the
    test's own table."""
    row = {
        "participant_id": identity,
        "state": state,
        "version": time.time_ns(),
        "stale_after_s": 60,
        "host_proof": "it-host|boot||ns|7|1",
    }
    if beat is not None:
        row["heartbeat_at"] = beat
    await ch.insert(provider_participants.TABLE, [row])


@pytest.mark.asyncio
async def test_a_process_writing_clickhouse_with_no_cell_row_here_refuses_prepare_and_restore(
    stores, monkeypatch
) -> None:
    """A `loom provider` command, or a process beating into another Postgres (one left on
    the old endpoint after a restore to a new one), writes this ClickHouse with no live cell
    row in this cell's Postgres: prepare names it and registers nothing, and restore
    refuses while it runs. A row this Postgres holds from before a restore, an hour old,
    does not account for it. A retired participant, and one silent past the window, count
    for neither."""
    ch, _live_ids = stores
    command, retired, silent = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _participant(ch, process_identity())  # the command's own: never counted
    await _participant(ch, command)
    await _participant(ch, retired)
    await _participant(ch, retired, "retired")
    await _participant(ch, silent, beat=datetime.now(UTC) - timedelta(hours=1))
    stale = {**instances.cell_row(), "instance_id": "restored-" + uuid.uuid4().hex}
    stale["fingerprint"] = json.dumps({"participant_id": str(command)})
    await _beat(stale)
    await pg.execute(
        "UPDATE loom.cell_heartbeats SET heartbeat_at = now() - interval '1 hour' "
        "WHERE instance_id = $1",
        stale["instance_id"],
    )
    with pytest.raises(cell_prepare.Refused) as refused:
        await _prepare(ch, _args(), _router_transport())
    assert str(refused.value).startswith(
        f"participant {command} on it-host write(s) this ClickHouse with no cell row"
    )
    assert str(process_identity()) not in str(refused.value)
    assert str(retired) not in str(refused.value) and str(silent) not in str(refused.value)
    assert await directory.first_cell() is None
    # Restore counts every participant, whatever Postgres it beats into.
    monkeypatch.setattr(instances, "read_live", _live([]))
    with pytest.raises(ValueError, match=f"participant {command} on it-host") as restore:
        await cell_restore_stores.stopped_and_schema(ch)
    assert "stop every process before restore" in str(restore.value)
    await _participant(ch, command, "retired")
    found = await provider_participants.recent(ch, window_s=30.0, live_s=30.0)
    assert [str(r["participant_id"]) for r in found] == [str(process_identity())]


@pytest.mark.asyncio
async def test_the_first_cell_prepares_beside_a_workers_child_with_loom_cell_unset(
    stores,
) -> None:
    """The default workers child writes its cell row with LOOM_CELL unset (cell ''),
    carrying its participant id: prepare passes before the LOOM_CELL rollout, which it
    comes before (fails while the child writes the row only with LOOM_CELL set)."""
    ch, _live_ids = stores
    child = uuid.uuid4()
    await _participant(ch, process_identity())
    await _participant(ch, child)
    reported = json.loads(instances.cell_row()["fingerprint"])
    await _beat(
        {
            "instance_id": "child-" + uuid.uuid4().hex,
            "cell": "",
            "tenancy_mode": "",
            "fingerprint": json.dumps({**reported, "participant_id": str(child)}),
        }
    )
    assert await _prepare(ch, _args(), _router_transport()) == 0
    assert (await _cell_rows())["first"] == (True, "eu-1")


async def _carrying(identity: uuid.UUID, *, age_s: float = 0.0) -> None:
    """A cell row of the cell's Postgres carrying `identity`, its last beat `age_s` ago."""
    instance = "proc-" + uuid.uuid4().hex
    await _beat(
        {
            **instances.cell_row(),
            "instance_id": instance,
            "fingerprint": json.dumps({"participant_id": str(identity)}),
        }
    )
    await pg.execute(
        "UPDATE loom.cell_heartbeats SET heartbeat_at = now() - make_interval(secs => $2) "
        "WHERE instance_id = $1",
        instance,
        age_s,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("interval", "beat_s", "row_s"), [(10.0, 5.0, 45.0), (30.0, 85.0, 110.0)])
async def test_a_stopping_process_is_carried_through_its_drains(
    stores, monkeypatch, interval: float, beat_s: float, row_s: float
) -> None:
    """A stop beat writes no cell row, and the participant beats on through the shutdown's
    drains and retirement: a live participant beside its process's cell row `row_s` old is
    the cell's (fails while the cell row carries it only for the window plus 10 s)."""
    monkeypatch.setattr(settings, "instance_heartbeat_seconds", interval)
    ch, _live_ids = stores
    stopping = uuid.uuid4()
    await _participant(ch, stopping, beat=datetime.now(UTC) - timedelta(seconds=beat_s))
    await _carrying(stopping, age_s=row_s)
    window_s = instances.live_window_s()
    (found,) = await cell_participants.writing(ch, window_s=window_s)
    assert found.participant_id == str(stopping)
    assert await cell_participants.unaccounted(ch, None, window_s=window_s) == []


@pytest.mark.asyncio
async def test_the_rescan_watch_counts_a_participant_however_briefly_it_ran(stores) -> None:
    """`quick` registers and retires between two reads of attach's watch, with no cell row:
    it is refused (fails while the read leaves out every retired row). `booted` is read
    before its first cell beat, then writes one and retires: it is the cell's. `dead` beat
    two hours ago and another process proves its death during the rescan: its retired row
    keeps that beat and is not counted, nor is `before`, which retired before the start."""
    ch, _live_ids = stores
    quick, booted, dead, before = (uuid.uuid4() for _ in range(4))
    last_beat = datetime.now(UTC) - timedelta(hours=2)
    await _participant(ch, dead, beat=last_beat)
    await _participant(ch, before)
    await _participant(ch, before, "retired")
    await asyncio.sleep(0.01)
    since = cell_participants.Since(
        postgres=await pg.fetchval("SELECT clock_timestamp()"),
        clickhouse=str((await ch.query_one("SELECT toString(now64(3)) AS t"))["t"]),
    )
    await asyncio.sleep(0.01)
    watch = cell_attach_beats.Watch(ch, since, "eu-1")
    await _participant(ch, booted)
    await watch.read_once()
    await _participant(ch, quick)
    await _participant(ch, quick, "retired")
    await _carrying(booted)
    await _participant(ch, booted, "retired")
    proof = retirement.RetirementProof(
        dead, provider_process.certified("it-host|boot||ns|7|1"), time.time_ns()
    )
    await provider_participants.record_retirement(proof, ch=ch, last_beat=last_beat)
    await watch.read_once()
    assert [r.subject for r in watch.refusals()] == [f"participant {quick} on it-host"]
