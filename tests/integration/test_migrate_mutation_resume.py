"""A migration's mutations against a live ClickHouse: a rerun waits on the mutation
a timed-out run started instead of issuing the statement again, and every statement
kind's mutation is matched to its statement on the release under test (the formatter and
`system.mutations.command` space a statement differently, and a new release may
change either). Each case migrates one file from its own directory with a 2 s wait,
on a seeded table whose merges are stopped so its mutation cannot finish. A statement
that starts no mutation on a table that is not replicated does not wait at all.

Skips cleanly when LOOM_CH_HOST is unset."""

from __future__ import annotations

import functools
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)


def _command(mig_dir: Path) -> list[str]:
    return [
        sys.executable,
        "-u",
        "-m",
        "server.cli",
        "migrate",
        "--migrations-dir",
        str(mig_dir),
    ]


def _env(wait_s: int = 2) -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(ROOT), "LOOM_MIGRATE_MUTATION_WAIT_S": str(wait_s)}


def _migrate(mig_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _command(mig_dir), cwd=ROOT, env=_env(), capture_output=True, text=True, timeout=300
    )


@pytest.fixture
def seeded(ch_client: Any, tmp_path: Path) -> Iterator[tuple[str, str, Path]]:
    """(table, migration file name, its directory): a seeded table with a minmax index
    and a projection, merges stopped. Dropped, with the file's ledger row, when the
    test ends."""
    tag = uuid.uuid4().hex[:8]
    table, name = f"_itest_mutation_{tag}", f"1999_itest_mutation_{tag}.sql"
    ch_client.command(
        f"CREATE TABLE loom.{table} (id UInt64, v String, c UInt8, "
        "INDEX v_idx v TYPE minmax GRANULARITY 1) ENGINE = MergeTree ORDER BY id"
    )
    ch_client.command(f"INSERT INTO loom.{table} SELECT number, 'a', number % 2 FROM numbers(100)")
    ch_client.command(f"SYSTEM STOP MERGES loom.{table}")
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    try:
        yield table, name, mig_dir
    finally:
        ch_client.command(f"DROP TABLE IF EXISTS loom.{table} SYNC")
        ch_client.command(
            "ALTER TABLE loom._migrations DELETE WHERE filename = {f:String} "
            "SETTINGS mutations_sync = 2",
            parameters={"f": name},
        )


def _mutations(ch: Any, table: str) -> list[tuple[str, str]]:
    return [
        (str(r[0]), str(r[1]))
        for r in ch.query(
            "SELECT mutation_id, command FROM system.mutations "
            "WHERE database = currentDatabase() AND table = {t:String} ORDER BY create_time",
            parameters={"t": table},
        ).result_rows
    ]


def _recorded(ch: Any, name: str) -> bool:
    rows = ch.query(
        "SELECT count() FROM loom._migrations FINAL WHERE filename = {f:String}",
        parameters={"f": name},
    ).result_rows
    return bool(rows[0][0])


def test_a_rerun_waits_on_the_running_mutation_instead_of_issuing_it_again(
    ch_client: Any, seeded: tuple[str, str, Path]
) -> None:
    table, name, mig_dir = seeded
    (mig_dir / name).write_text(f"ALTER TABLE loom.{table} UPDATE v = 'x' WHERE id IN (1, 2);\n")

    first = _migrate(mig_dir)
    assert first.returncode == 1, first.stdout + first.stderr
    assert "the next run waits on them" in first.stderr, first.stderr
    mutations = _mutations(ch_client, table)
    assert len(mutations) == 1 and "UPDATE" in mutations[0][1], mutations
    assert mutations[0][0] in first.stderr, first.stderr

    second = _migrate(mig_dir)
    assert second.returncode == 1, second.stdout + second.stderr
    assert "an earlier run started" in second.stdout, second.stdout
    assert _mutations(ch_client, table) == mutations

    # The third run waits on the same mutation, which finishes once merges start.
    third = subprocess.Popen(
        _command(mig_dir),
        cwd=ROOT,
        env=_env(wait_s=120),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert third.stdout is not None
    out = []
    for line in third.stdout:
        out.append(line)
        if "an earlier run started" in line:
            ch_client.command(f"SYSTEM START MERGES loom.{table}")
    assert third.wait(timeout=300) == 0, "".join(out)
    assert any("an earlier run started" in line for line in out), "".join(out)
    assert _mutations(ch_client, table) == mutations  # not issued again
    assert _recorded(ch_client, name)
    rows = ch_client.query(f"SELECT count() FROM loom.{table} WHERE v = 'x'").result_rows
    assert rows[0][0] == 2


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE loom.{t} UPDATE v = 'y' WHERE id IN (3, 4)",
        "ALTER TABLE loom.{t} DELETE WHERE id = 5",
        "ALTER TABLE loom.{t} MATERIALIZE INDEX v_idx",
        "ALTER TABLE loom.{t} MATERIALIZE PROJECTION by_v",
        "DELETE FROM loom.{t} WHERE c = 1",
    ],
)
def test_each_statement_kind_waits_on_its_own_mutation(
    ch_client: Any, seeded: tuple[str, str, Path], statement: str
) -> None:
    table, name, mig_dir = seeded
    if "PROJECTION" in statement:
        # A lightweight delete refuses a table with a projection, so only this case adds one.
        ch_client.command(
            f"ALTER TABLE loom.{table} ADD PROJECTION by_v (SELECT * ORDER BY v)",
            settings={"alter_sync": 2},
        )
    (mig_dir / name).write_text(statement.format(t=table) + ";\n")

    r = _migrate(mig_dir)
    assert r.returncode == 1, r.stdout + r.stderr
    mutations = _mutations(ch_client, table)
    assert len(mutations) == 1, mutations
    # The timeout names the mutation the run waited on.
    assert f"still running after 2 s: {mutations[0][0]} " in r.stderr, (mutations, r.stderr)
    assert not _recorded(ch_client, name)
    rerun = _migrate(mig_dir)
    assert "an earlier run started" in rerun.stdout, rerun.stdout + rerun.stderr
    assert _mutations(ch_client, table) == mutations


def test_metadata_statements_on_a_merge_tree_table_do_not_sleep(
    ch_client: Any, seeded: tuple[str, str, Path]
) -> None:
    from server.core.schema.migrate_mutations import FileMutations
    from server.settings import settings

    table, _, _ = seeded
    # `ENGINE = MergeTree` is SharedMergeTree on ClickHouse Cloud and
    # ReplicatedMergeTree in a Replicated database: those keep the looks.
    engine = ch_client.query(
        "SELECT engine FROM system.tables WHERE database = currentDatabase() AND name = {t:String}",
        parameters={"t": table},
    ).result_rows[0][0]
    late = engine.startswith(("Replicated", "Shared"))
    mutations = FileMutations(ch_client, level=2, wait_s=10, cluster=settings.ch_cluster)
    began = time.monotonic()
    for n in range(3):
        stmt = f"ALTER TABLE loom.{table} MODIFY COLUMN v String DEFAULT '{n}'"
        mutations.run(n, stmt, table, functools.partial(ch_client.command, stmt))
    mutations.finish()
    took = time.monotonic() - began
    if late:
        assert took >= 5.5, (engine, took)  # two statements' looks, then the grace
    else:
        assert took < 1.5, (engine, took)
    known = ch_client.query(
        "SELECT count() FROM system.clusters WHERE cluster = {c:String}",
        parameters={"c": settings.ch_cluster},
    ).result_rows[0][0]
    if not known:
        assert mutations.cluster == ""
