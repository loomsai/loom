"""Stopped-cell store identity, schema and direct access probes for metadata restore."""

from __future__ import annotations

import contextlib
from typing import Any

from server.cli import cell_participants
from server.cli import cell_restore_pg as local
from server.core import cell, cell_probe, instances, leases, object_store, pg, pg_profile
from server.settings import settings


async def identity(ch: Any, conn: Any) -> dict[str, Any]:
    recorded = await pg_profile.recorded_authority(ch)
    held = await local.identity(conn)
    if recorded is None or recorded["authority"] != "postgres":
        raise ValueError("ClickHouse records no Postgres authority")
    pg.same_deployment(held, recorded)
    return held


def check_descriptor(value: dict[str, Any], recorded: dict[str, Any]) -> None:
    from server.boot import operator_orgs

    if value["cell"] != settings.cell or value["deployment_id"] != recorded["deployment_id"]:
        raise ValueError("directory cell identity differs from this configuration")
    if (value["bucket"], value["bucket_prefix"]) != (
        settings.document_s3_bucket,
        settings.document_s3_prefix if settings.document_s3_bucket else "",
    ):
        raise ValueError("directory bucket name or prefix differs from this configuration")
    cell.set_operator_orgs(operator_orgs)
    mine = cell.fingerprint(recorded["deployment_id"])
    if value["current_fp"] is not None and not any(
        cell.matches(mine, cell.json_object(value[key])) for key in ("current_fp", "next_fp")
    ):
        raise ValueError("the CLI configuration matches neither directory fingerprint")


def configuration_recovery_required(own: dict[str, Any] | None, deployment_id: str) -> bool:
    """Report retained acceptance separately from the missing-own prepare step."""
    if own is None:
        return False
    mine = cell.fingerprint(deployment_id)
    return not any(cell.matches(mine, own[key]) for key in ("current_fp", "next_fp"))


async def stopped_and_schema(ch: Any) -> None:
    from server.core.paths import MIGRATIONS_DIR
    from server.core.schema.journal import migration_number, sorted_migrations
    from server.core.schema.migrate import ledger_report

    if await instances.read_live(ch, all_deployments=True):
        raise ValueError(
            "a cell process reports live; stop every process before restore "
            "(restored beats may be stale)"
        )
    # Whatever Postgres it beats into: one on another endpoint is invisible above.
    if found := await cell_participants.writing(ch, window_s=instances.live_window_s()):
        raise ValueError(
            f"a process writes this ClickHouse ({cell_participants.names(found)}): stop every "
            "process before restore"
        )
    recent = await ch.query_one(
        "SELECT count() AS n FROM loom.worker_status "
        "WHERE pass_finished > now64(3) - toIntervalSecond({s:UInt32})",
        {"s": 2 * settings.supervisor_lease_ttl_s},
    )
    if recent and int(recent["n"]):
        raise ValueError(
            "a worker finished a pass within the last "
            f"{2 * settings.supervisor_lease_ttl_s} s: stop every worker, wait that long after "
            "the last one stops, and rerun"
        )
    rows = await ch.query_all(
        "SELECT filename, toString(checksum) AS checksum FROM loom._migrations FINAL"
    )
    files = sorted_migrations(MIGRATIONS_DIR.glob("*.sql"))
    report = ledger_report({r["filename"]: r["checksum"] for r in rows}, files)
    last = max((migration_number(f.name) or 0 for f in files), default=0)
    older_unknown = [name for name in report.ledger_only if (migration_number(name) or 0) <= last]
    if report.pending or report.drift or report.stranded or older_unknown:
        raise ValueError(
            "ClickHouse schema is not current: run offline loom migrate before cell restore"
        )


async def nonces(ch: Any, conn: Any) -> None:
    """Each store returns a fresh probe nonce written on restore's own session."""
    from server.cli import cell_prepare

    values = cell_prepare.new_nonces()
    try:
        await cell_prepare.write_nonces(ch, values, execute=conn.execute)
        await _read_nonces(ch, conn, values)
    except BaseException:  # Nonce cleanup preserves the first failure or cancellation.
        with contextlib.suppress(BaseException):
            await cell_prepare.delete_nonces(ch, values, execute=conn.execute)
        raise
    await cell_prepare.delete_nonces(ch, values, execute=conn.execute)


async def _read_nonces(ch: Any, conn: Any, values: dict[str, str | None]) -> None:
    from server.cli import cell_prepare

    name = cell_probe.NONCE_NAME
    if (
        await conn.fetchval("SELECT nonce FROM loom.cell_probe WHERE name=$1", name)
        != values["postgres"]
    ):
        raise ValueError("Postgres did not return the fresh restore nonce")
    found = await ch.query_one(
        f"SELECT holder FROM {leases.LOCK_TABLE} WHERE name={{name:String}}", {"name": name}
    )
    if found is None or found["holder"] != values["clickhouse"]:
        raise ValueError("ClickHouse did not return the fresh restore nonce")
    if values["bucket"] is not None:
        data = await object_store.read(cell_prepare.nonce_location())
        if data != values["bucket"].encode():
            raise ValueError("the bucket did not return the fresh restore nonce")
