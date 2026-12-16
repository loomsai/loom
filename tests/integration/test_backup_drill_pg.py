"""scripts/ops/backup_drill.sh --postgres against a real Postgres, with the real psql,
pg_dump and pg_restore: it restores every table of a migrated database (`_pg_database`)
at its snapshot count, also on a cell-prepared schema with the org triggers present and
as a role holding only the grants the docs name, and leaves no scratch database behind,
also after a TERM during pg_restore. It refuses a target another session is connected
to, whether that session is the drill's own role or another role, and a role without the
privileges of pg_read_all_stats. The ClickHouse stages run against the unit test's fakes
(`tests/_backup_drill_fakes.py`)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
import shutil
import signal
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest

from server.core import cell_triggers, pg
from tests._backup_drill_fakes import (
    CLICKHOUSE_ENV,
    drill_argv,
    drill_env,
    make_sandbox,
    run_drill,
    write_tool,
)
from tests.integration._pg_database import drop_database, own_database

_OWN = {"v": 1, "fields": {}}


def _admin_dsn() -> str:
    return os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")


def _as_role(dsn: str, role: str, password: str) -> str:
    url = urlsplit(dsn)
    return urlunsplit(url._replace(netloc=f"{role}:{password}@{url.netloc.rpartition('@')[2]}"))


async def _connect(dsn: str, **kwargs: Any) -> Any:
    import asyncpg

    return await asyncpg.connect(dsn, **kwargs)


def _major(tool: str) -> int:
    """`pg_dump (PostgreSQL) 18.1 (...)` -> 18."""
    version = subprocess.run([tool, "--version"], capture_output=True, text=True, check=True)
    return int(version.stdout.split(")", 1)[1].split(".")[0])


@pytest.fixture
async def clients() -> None:
    """pg_dump and pg_restore at least as new as the server: a skip only off CI."""
    admin_dsn = _admin_dsn()
    if not shutil.which("jq"):
        pytest.skip("jq not installed")
    dump = shutil.which("pg_dump")
    if dump is None or not shutil.which("pg_restore") or not shutil.which("psql"):
        if os.environ.get("CI"):
            pytest.fail("pg_dump, pg_restore and psql must be on PATH in CI")
        pytest.skip("the Postgres client tools are not installed")
    client = _major(dump)
    admin = await _connect(admin_dsn)
    try:
        server = int(await admin.fetchval("SHOW server_version_num")) // 10000
    finally:
        await admin.close()
    assert client >= server, f"pg_dump {client} is older than the server's Postgres {server}"


def _box(tmp_path: Path, drill_dsn: str) -> Path:
    env_file = f"{CLICKHOUSE_ENV}LOOM_PG_DRILL_DSN={drill_dsn}\nLOOM_PG_DSN={_admin_dsn()}\n"
    return make_sandbox(tmp_path / "box", env_file)


async def _scratch_exists(name: str) -> bool:
    admin = await _connect(_admin_dsn())
    try:
        return bool(
            await admin.fetchval("SELECT count(*) FROM pg_database WHERE datname = $1", name)
        )
    finally:
        await admin.close()


@contextlib.asynccontextmanager
async def _target(*, cell_prepared: bool = False) -> AsyncIterator[tuple[str, str]]:
    """A migrated database holding rows, its DSN and its name; the scratch database
    is dropped afterwards whatever the drill left."""
    async with own_database() as dsn:
        name = urlsplit(dsn).path.lstrip("/")
        conn = await _connect(dsn, server_settings={"loom.tenancy_checked": "on"})
        await pg.init_connection(conn)
        try:
            if cell_prepared:
                await conn.execute(
                    "INSERT INTO loom.cell_first (is_first, cell) VALUES (true, 'eu-1')"
                )
                await conn.execute("INSERT INTO loom.tenancy_mode (mode) VALUES ('enforced')")
                await conn.execute(
                    "INSERT INTO loom.cell_self (current_fp, next_fp) VALUES ($1::jsonb, NULL)",
                    _OWN,
                )
            await conn.executemany(
                "INSERT INTO loom.tenancy (org) VALUES ($1)", [("org-a",), ("org-b",)]
            )
            if cell_prepared:
                await cell_triggers.ensure(conn)
                assert await cell_triggers.missing(conn) == []
            await conn.executemany(
                "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ($1, $2, 1)",
                [(org, f"s{i}") for org in ("org-a", "org-b") for i in range(500)],
            )
        finally:
            await conn.close()
        try:
            yield dsn, name
        finally:
            await drop_database(_admin_dsn(), f"{name}_drill")


async def _counts(dsn: str) -> dict[str, int]:
    conn = await _connect(dsn)
    try:
        tables = await conn.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'loom' AND table_type = 'BASE TABLE'"
        )
        return {
            r["table_name"]: await conn.fetchval(f'SELECT count(*) FROM loom."{r["table_name"]}"')
            for r in tables
        }
    finally:
        await conn.close()


def _restored(stdout: str) -> dict[str, int]:
    """The per-table lines printed after the restore."""
    section = stdout[stdout.index("Postgres restore →") :]
    return {m[1]: int(m[2]) for m in re.finditer(r"^  (\w+) +(\d+)$", section, re.M)}


@pytest.mark.parametrize("cell_prepared", [False, True])
async def test_the_drill_restores_every_table_at_its_snapshot_count(
    clients: None, tmp_path: Path, cell_prepared: bool
) -> None:
    async with _target(cell_prepared=cell_prepared) as (dsn, name):
        r = await asyncio.to_thread(run_drill, _box(tmp_path, dsn), "--postgres")
        assert r.returncode == 0, r.stdout + r.stderr
        counts = await _counts(dsn)
        assert counts["scope_generations"] == 1000 and counts["tenancy"] == 2
        assert _restored(r.stdout) == counts
        assert "every restored Postgres table matches the snapshot" in r.stdout
        assert f"postgres counts: {len(counts)} tables in " in r.stdout
        assert "postgres dump: " in r.stdout and "postgres restore: " in r.stdout
        assert not await _scratch_exists(f"{name}_drill")


async def test_a_term_during_pg_restore_still_drops_the_scratch_database(
    clients: None, tmp_path: Path
) -> None:
    """A pg_restore first on PATH waits for the test, which holds an uncommitted
    CREATE SCHEMA loom in the scratch database, so the real pg_restore is connected and
    blocked when the TERM lands; the drop WITH (FORCE) still ends both sessions."""
    async with _target() as (dsn, name):
        box = _box(tmp_path, dsn)
        started, go = tmp_path / "started", tmp_path / "go"
        write_tool(
            box / "bin/pg_restore",
            "#!/usr/bin/env bash\n"
            f'touch "{started}"\n'
            f'while [[ ! -e "{go}" ]]; do sleep 0.05; done\n'
            f'exec "{shutil.which("pg_restore")}" "$@"\n',
        )
        proc = await asyncio.create_subprocess_exec(
            *drill_argv(box, "--postgres"),
            env=drill_env(box),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        holder = None
        try:
            deadline = time.monotonic() + 60
            while not started.exists():
                assert time.monotonic() < deadline and proc.returncode is None
                await asyncio.sleep(0.05)
            holder = await _connect(urlunsplit(urlsplit(dsn)._replace(path=f"/{name}_drill")))
            tx = holder.transaction()
            await tx.start()
            await holder.execute("CREATE SCHEMA loom")
            go.touch()
            admin = await _connect(_admin_dsn())
            try:
                while not await admin.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = $1 "
                    "AND application_name = 'pg_restore' AND wait_event_type = 'Lock'",
                    f"{name}_drill",
                ):
                    assert time.monotonic() < deadline and proc.returncode is None
                    await asyncio.sleep(0.05)
            finally:
                await admin.close()
            os.killpg(proc.pid, signal.SIGTERM)
            out, err = await asyncio.wait_for(proc.communicate(), 60)
        finally:
            if proc.returncode is None:
                os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
            if holder is not None:
                holder.terminate()
        assert proc.returncode == 143, (out + err).decode()
        assert f"scratch database {name}_drill dropped" in out.decode()
        assert not await _scratch_exists(f"{name}_drill")


async def test_a_second_session_on_the_target_is_refused(clients: None, tmp_path: Path) -> None:
    async with _target() as (dsn, name):
        other = await _connect(dsn)
        try:
            r = await asyncio.to_thread(run_drill, _box(tmp_path, dsn), "--postgres")
        finally:
            await other.close()
        assert r.returncode == 1
        assert f"another session is connected to {name}: pid " in r.stderr
        assert "postgres dump:" not in r.stdout
        assert not await _scratch_exists(f"{name}_drill")


async def _on(dsn: str, *statements: str) -> None:
    conn = await _connect(dsn)
    try:
        for statement in statements:
            await conn.execute(statement)
    finally:
        await conn.close()


@contextlib.asynccontextmanager
async def _roles(dsn: str) -> AsyncIterator[tuple[str, str, str]]:
    """A drill role (LOGIN CREATEDB, with the grants the docs name on schema loom) and
    an app role, each with a password; their sessions, grants and roles are removed
    afterwards. No connection of the test's own stays open on the target."""
    suffix = secrets.token_hex(4)
    drill, app, password = f"it_drill_{suffix}", f"it_app_{suffix}", secrets.token_hex(8)
    await _on(
        _admin_dsn(),
        f"CREATE ROLE {drill} LOGIN CREATEDB PASSWORD '{password}'",
        f"CREATE ROLE {app} LOGIN PASSWORD '{password}'",
    )
    try:
        await _on(
            dsn,
            f"GRANT USAGE ON SCHEMA loom TO {drill}",
            f"GRANT SELECT ON ALL TABLES IN SCHEMA loom TO {drill}",
            f"GRANT SELECT ON ALL SEQUENCES IN SCHEMA loom TO {drill}",
        )
        yield drill, app, password
    finally:
        await _on(
            _admin_dsn(),
            f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE usename IN ('{drill}', '{app}')",
        )
        await _on(dsn, f"DROP OWNED BY {drill}, {app}")
        await _on(_admin_dsn(), f"DROP ROLE {drill}", f"DROP ROLE {app}")


async def test_a_drill_role_with_the_documented_grants_restores_every_table(
    clients: None, tmp_path: Path
) -> None:
    """Not a superuser: CREATEDB, pg_read_all_stats and read access to schema loom,
    its sequences included, which pg_dump reads."""
    async with _target() as (dsn, name), _roles(dsn) as (drill, _app, password):
        await _on(_admin_dsn(), f"GRANT pg_read_all_stats TO {drill}")
        box = _box(tmp_path, _as_role(dsn, drill, password))
        r = await asyncio.to_thread(run_drill, box, "--postgres")
        assert r.returncode == 0, r.stdout + r.stderr
        assert _restored(r.stdout) == await _counts(dsn)
        assert "every restored Postgres table matches the snapshot" in r.stdout
        assert not await _scratch_exists(f"{name}_drill")


async def test_another_roles_session_is_refused_when_the_drill_role_sees_it(
    clients: None, tmp_path: Path
) -> None:
    async with _target() as (dsn, name), _roles(dsn) as (drill, app, password):
        await _on(_admin_dsn(), f"GRANT pg_read_all_stats TO {drill}")
        sleeper = await _connect(_as_role(dsn, app, password))
        sleep = asyncio.create_task(sleeper.execute("SELECT pg_sleep(60)"))
        try:
            box = _box(tmp_path, _as_role(dsn, drill, password))
            r = await asyncio.to_thread(run_drill, box, "--postgres")
        finally:
            sleeper.terminate()
            with contextlib.suppress(Exception):
                await sleep
        assert r.returncode == 1, r.stdout + r.stderr
        assert f"another session is connected to {name}: pid " in r.stderr
        assert f"role {app}" in r.stderr
        assert "postgres dump:" not in r.stdout
        assert not await _scratch_exists(f"{name}_drill")


async def test_a_drill_role_without_pg_read_all_stats_is_refused(
    clients: None, tmp_path: Path
) -> None:
    async with _target() as (dsn, name), _roles(dsn) as (drill, _app, password):
        box = _box(tmp_path, _as_role(dsn, drill, password))
        r = await asyncio.to_thread(run_drill, box, "--postgres")
        assert r.returncode == 1, r.stdout + r.stderr
        assert f"GRANT pg_read_all_stats TO {drill}" in r.stderr
        assert "postgres dump:" not in r.stdout
        assert not await _scratch_exists(f"{name}_drill")
