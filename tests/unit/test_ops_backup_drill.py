"""scripts/ops/backup_drill.sh against a fake curl and fake backup and restore
tools: the password never reaches an argv, an incomplete manifest, a failed
table or a dump that leaves out a table the server lists fails the drill, and --full-restore restores
into the scratch database only, compares its counts with the manifest, maps
the restore's exit codes and drops the scratch database on every exit.

With --postgres, fake psql, pg_dump and pg_restore record their argv, their
libpq environment and the service file: the drill refuses a target that is
unset, names the serving database, hides other roles' sessions or has another
client connected, before any dump; dumps one exported snapshot of schema loom;
restores it with the tenancy marker into the scratch database only; compares
every count; and drops the scratch database WITH (FORCE) on every exit."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests._backup_drill_fakes import (
    drill_argv,
    drill_env,
    make_sandbox,
    run_drill,
    write_tool,
)

PG_TABLES = ["memory_heads", "tenancy", "scope_generations"]
SNAPSHOT = "00000003-0000001B-1"
SERVING = "postgres://app:pw@db.example:5432/cell"
COPY = "postgres://drill:p%40ss@copy.example:6432/cell?sslmode=require&options=-c%20work_mem%3D64MB"

# One script for psql, pg_dump and pg_restore: each call appends its argv, its
# libpq environment and the service file to DRILL_PG_LOG, then answers.
FAKE_PG = """
import json, os, re, sys, time
E = os.environ.get
tool = os.path.basename(sys.argv[0])
entry = {"tool": tool, "argv": sys.argv[1:]}
entry.update({k: E(k) for k in ("PGSERVICE", "PGSERVICEFILE", "PGPASSWORD")})
service = E("PGSERVICEFILE")
if service and os.path.exists(service):
    entry["service_file"] = open(service).read()
    entry["mode"] = os.stat(service).st_mode & 0o777
    if tool == "pg_dump":  # what the scratch directory holds when the dump starts
        entry["scratch"] = sorted(os.listdir(os.path.dirname(service)))
with open(E("DRILL_PG_LOG"), "a") as f:
    f.write(json.dumps(entry) + "\\n")
tables = E("DRILL_PG_TABLES").split()


def count(sql):
    table = re.search(r'loom\\."([^"]+)"', sql).group(1)
    return E("DRILL_PG_SHORT_COUNT", "2") if table == E("DRILL_PG_SHORT") else "3"


if tool == "pg_dump":
    out = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--file="))
    os.makedirs(out)
    open(os.path.join(out, "toc.dat"), "w").write("x" * 100)
    if E("DRILL_PG_DUMP_RC"):
        print("pg_dump: error: dump failed", file=sys.stderr)
    sys.exit(int(E("DRILL_PG_DUMP_RC", "0")))
if tool == "pg_restore":
    if E("DRILL_PG_RESTORE_HANG"):
        time.sleep(60)
    if E("DRILL_PG_RESTORE_RC"):
        print("pg_restore: error: restore failed", file=sys.stderr)
    sys.exit(int(E("DRILL_PG_RESTORE_RC", "0")))
if "-c" in sys.argv:
    sql = sys.argv[-1]  # the statement; the first -c sets client_min_messages
    if "pg_has_role" in sql:
        print(E("DRILL_PG_STATS", "t") + "\\tdrill")
    elif "pg_stat_activity" in sql:
        print(E("DRILL_PG_OTHERS", ""))
    elif sql.startswith("CREATE DATABASE") and E("DRILL_PG_CREATE_FAILS"):
        print("ERROR:  permission denied to create database", file=sys.stderr)
        sys.exit(1)
    elif "information_schema.tables" in sql:
        print("\\n".join(t for t in tables if t != E("DRILL_PG_LOST")))
    elif "count(*)" in sql:
        print(count(sql))
    sys.exit(0)
for line in sys.stdin:  # the snapshot session
    if "pg_export_snapshot" in line:
        out = E("DRILL_PG_SNAPSHOT")
    elif "pg_total_relation_size" in line:
        out = "8192000"
    elif "information_schema.tables" in line:
        out = "\\n".join(tables)
    elif "__end__" in line:
        out = "__end__"
    elif "count(*)" in line:
        out = "3"
    else:
        continue
    print(out, flush=True)
"""


@pytest.fixture
def sandbox(tmp_path: Path) -> Path:
    if not shutil.which("jq"):
        pytest.skip("jq not installed")
    box = make_sandbox(tmp_path)
    fake = f"#!{sys.executable}\n{FAKE_PG}"
    for tool in ("psql", "pg_dump", "pg_restore"):
        write_tool(box / "bin" / tool, fake)
    return box


def _drill(box: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return run_drill(box, *args, **_pg_env(box, env))


def _pg_env(box: Path, env: dict[str, str]) -> dict[str, str]:
    return {
        "DRILL_PG_LOG": str(box / "pg_log"),
        "DRILL_PG_TABLES": " ".join(PG_TABLES),
        "DRILL_PG_SNAPSHOT": SNAPSHOT,
        "LOOM_PG_DSN": SERVING,
        "LOOM_PG_DRILL_DSN": COPY,
        **env,
    }


def _pg_calls(box: Path) -> list[dict[str, Any]]:
    log = box / "pg_log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def _sql(call: dict[str, Any]) -> str:
    return call["argv"][-1] if "-c" in call["argv"] else ""


def _ran(box: Path, prefix: str) -> list[dict[str, Any]]:
    return [c for c in _pg_calls(box) if _sql(c).startswith(prefix)]


def _tools(box: Path) -> list[str]:
    return [c["tool"] for c in _pg_calls(box)]


def test_a_clean_dump_passes_and_the_password_stays_out_of_argv(sandbox: Path) -> None:
    r = _drill(sandbox)
    assert r.returncode == 0, r.stderr
    assert "all 10 table files match row counts" in r.stdout
    argv = (sandbox / "argv").read_text()
    assert "s3cr" not in argv and "https://ch.example:8443/" in argv
    assert 'user = "u:s3cr\\"et"' in (sandbox / "stdin").read_text()
    assert "clickhouse backup: " in r.stdout and _pg_calls(sandbox) == []


def test_a_table_the_backup_failed_fails_the_drill(sandbox: Path) -> None:
    r = _drill(sandbox, DRILL_FAIL="audit_log")
    assert r.returncode == 1 and "recorded errors for: audit_log" in r.stderr


def test_a_dump_missing_a_server_table_fails_the_drill(sandbox: Path) -> None:
    r = _drill(sandbox, DRILL_TABLES="namespaces memory")
    assert r.returncode == 1 and "manifest lists" in r.stderr


def test_an_incomplete_manifest_fails_the_drill(sandbox: Path) -> None:
    r = _drill(sandbox, DRILL_COMPLETE="false")
    assert r.returncode == 1 and "not marked complete" in r.stderr


def test_a_partial_backup_is_named(sandbox: Path) -> None:
    r = _drill(sandbox, DRILL_BACKUP_RC="1")
    assert r.returncode == 1 and "the backup is partial" in r.stderr


def _statements(box: Path) -> list[str]:
    return (box / "argv").read_text().splitlines()


def test_a_full_restore_loads_the_scratch_database_and_drops_it(sandbox: Path) -> None:
    r = _drill(sandbox, "--full-restore")
    assert r.returncode == 0, r.stderr
    assert "every restored table matches the manifest" in r.stdout
    assert "clickhouse restore: " in r.stdout
    argv = (sandbox / "restore_argv").read_text()
    assert argv.endswith("--database loom_drill") and "--password" not in argv
    statements = _statements(sandbox)
    create = next(i for i, s in enumerate(statements) if "CREATE DATABASE `loom_drill`" in s)
    assert "DROP DATABASE IF EXISTS `loom_drill`" in statements[create - 1]
    assert "DROP DATABASE IF EXISTS `loom_drill`" in statements[-1]


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"DRILL_RESTORE_RC": "2"}, "the restore refused"),
        ({"DRILL_RESTORE_RC": "1"}, "the restore is partial"),
        ({"DRILL_RESTORED": "1"}, "10 tables restored a row count other than the manifest's"),
    ],
)
def test_a_failed_restore_is_named_and_the_scratch_database_dropped(
    sandbox: Path, env: dict[str, str], message: str
) -> None:
    r = _drill(sandbox, "--full-restore", **env)
    assert r.returncode == 1 and message in r.stderr
    assert "DROP DATABASE IF EXISTS `loom_drill`" in _statements(sandbox)[-1]


@pytest.mark.parametrize("args", [("--bogus",), ("--postgres", "--bogus")])
def test_an_unknown_argument_changes_nothing(sandbox: Path, args: tuple[str, ...]) -> None:
    r = _drill(sandbox, *args)
    assert r.returncode == 1 and "unknown argument: --bogus" in r.stderr
    assert not (sandbox / "argv").exists() and _pg_calls(sandbox) == []


def test_fewer_rows_after_a_merge_in_the_scratch_database_is_a_warning(sandbox: Path) -> None:
    """A collapsing table may merge right after its attach; with no merge it
    must hold every dumped row (optimize_on_insert = 0 in the restore)."""
    r = _drill(sandbox, "--full-restore", DRILL_RESTORED="1", DRILL_MERGED="1")
    assert r.returncode == 0, r.stderr
    assert "collapsed by a merge after the attach" in r.stdout


def test_a_postgres_run_restores_one_snapshot_into_the_scratch_database(sandbox: Path) -> None:
    r = _drill(sandbox, "--postgres")
    assert r.returncode == 0, r.stderr
    dumps = [c for c in _pg_calls(sandbox) if c["tool"] == "pg_dump"]
    assert len(dumps) == 1
    assert f"--snapshot={SNAPSHOT}" in dumps[0]["argv"] and "--schema=loom" in dumps[0]["argv"]
    assert "--format=directory" in dumps[0]["argv"] and dumps[0]["PGSERVICE"] == "drill"
    # The ClickHouse dump is gone before pg_dump writes beside it.
    assert not [f for f in dumps[0]["scratch"] if f.endswith(".jsonl") or f == "manifest.json"]
    assert "backup.log" in dumps[0]["scratch"]
    (restore,) = [c for c in _pg_calls(sandbox) if c["tool"] == "pg_restore"]
    assert restore["PGSERVICE"] == "drill_restore"
    assert [a for a in restore["argv"] if a.startswith("--dbname")] == ["--dbname=cell_drill"]
    assert {"--exit-on-error", "--no-owner", "--jobs=4"} <= set(restore["argv"])
    # The snapshot session is one psql reading its statements from stdin.
    assert [c["PGSERVICE"] for c in _pg_calls(sandbox) if c["tool"] == "psql" and not _sql(c)] == [
        "drill"
    ]
    assert len(_ran(sandbox, 'CREATE DATABASE "cell_drill"')) == 1
    drops = _ran(sandbox, 'DROP DATABASE IF EXISTS "cell_drill" WITH (FORCE)')
    assert len(drops) == 2 and _sql(_pg_calls(sandbox)[-1]) == _sql(drops[0])
    restored_counts = [c for c in _pg_calls(sandbox) if "count(*)" in _sql(c)]
    assert {c["PGSERVICE"] for c in restored_counts} == {"drill_restore"}
    assert len(restored_counts) == len(PG_TABLES)
    assert "every restored Postgres table matches the snapshot" in r.stdout
    assert "postgres counts: 3 tables in " in r.stdout
    assert "postgres dump: 100 bytes in " in r.stdout
    assert "postgres restore: 8192000 bytes in " in r.stdout and " MB/s)" in r.stdout
    assert "scratch database cell_drill dropped" in r.stdout


def test_the_service_file_carries_the_uri_and_no_argv_holds_a_secret(sandbox: Path) -> None:
    r = _drill(sandbox, "--postgres")
    assert r.returncode == 0, r.stderr
    calls = _pg_calls(sandbox)
    for c in calls:
        assert c["mode"] == 0o600 and c["PGPASSWORD"] is None
        assert not any("p@ss" in a or "p%40ss" in a or "copy.example" in a for a in c["argv"])
    drill, restore = calls[0]["service_file"].split("[drill_restore]\n")
    assert drill.splitlines() == [
        "[drill]",
        "host=copy.example",
        "port=6432",
        "user=drill",
        "password=p@ss",
        "dbname=cell",
        "sslmode=require",
        "options=-c work_mem=64MB",
    ]
    assert "dbname=cell_drill" in restore.splitlines()
    assert "options=-c work_mem=64MB -c loom.tenancy_checked=on" in restore.splitlines()


def test_a_dsn_without_a_password_leaves_libpq_the_inherited_one(sandbox: Path) -> None:
    dsn = "postgres://loom@copy.example:5432/cell?sslmode=verify-full&sslrootcert=/etc/ca.pem"
    r = _drill(sandbox, "--postgres", LOOM_PG_DRILL_DSN=dsn, PGPASSWORD="inherited")
    assert r.returncode == 0, r.stderr
    calls = _pg_calls(sandbox)
    assert {c["PGPASSWORD"] for c in calls} == {"inherited"}
    assert calls[0]["service_file"].split("[drill_restore]\n")[0].splitlines() == [
        "[drill]",
        "host=copy.example",
        "port=5432",
        "user=loom",
        "dbname=cell",
        "sslmode=verify-full",
        "sslrootcert=/etc/ca.pem",
    ]


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"LOOM_PG_DRILL_DSN": ""}, "--postgres needs LOOM_PG_DRILL_DSN"),
        (
            {"LOOM_PG_DRILL_DSN": "postgresql://other:x@DB.example/cell?sslmode=require"},
            "names the host, port and database of LOOM_PG_DSN",
        ),
        ({"LOOM_PG_DRILL_DSN": "host=copy dbname=cell"}, "is not a postgres:// or postgresql://"),
        ({"LOOM_PG_DRILL_DSN": "postgres://a:5432,b:5432/cell"}, "names more than one host"),
        ({"LOOM_PG_DRILL_DSN": "postgres:///cell?host=a,b"}, "names more than one host"),
        ({"LOOM_PG_DRILL_DSN": "postgres://copy/cell?options=a%0Ab"}, "holds a line break"),
        ({"LOOM_PG_DRILL_DSN": "postgres://copy:5432"}, "names no database"),
        # Postgres cuts the scratch name at 63 bytes, back to the copy's own name.
        ({"LOOM_PG_DRILL_DSN": f"postgres://copy/{'c' * 63}"}, "is longer than 63 bytes"),
    ],
)
def test_a_refused_target_runs_no_postgres_statement(
    sandbox: Path, env: dict[str, str], message: str
) -> None:
    r = _drill(sandbox, "--postgres", **env)
    assert r.returncode == 1 and message in r.stderr
    assert _pg_calls(sandbox) == [] and not (sandbox / "argv").exists()


@pytest.mark.parametrize(
    "serving",
    [
        "postgres://app:pw@db.example:5432,copy.example:6432/cell?target_session_attrs=read-write",
        "postgres://app:pw@[::1]:5432,COPY.example:6432/cell",
    ],
)
def test_any_host_of_a_multi_host_serving_dsn_is_refused(sandbox: Path, serving: str) -> None:
    r = _drill(sandbox, "--postgres", LOOM_PG_DSN=serving)
    assert r.returncode == 1
    assert "names the host, port and database of LOOM_PG_DSN" in r.stderr
    assert _pg_calls(sandbox) == []


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql:///cell?host=/var/run/postgresql",
        "postgres://db.example/cell?port=6432",
        "postgres://db.example/?dbname=cell",
    ],
)
def test_the_serving_dsn_pasted_with_its_address_in_the_query_is_refused(
    sandbox: Path, dsn: str
) -> None:
    r = _drill(sandbox, "--postgres", LOOM_PG_DSN=dsn, LOOM_PG_DRILL_DSN=dsn)
    assert r.returncode == 1
    assert "names the host, port and database of LOOM_PG_DSN" in r.stderr
    assert _pg_calls(sandbox) == []


def test_a_query_host_list_of_the_serving_dsn_is_refused_on_any_host(sandbox: Path) -> None:
    serving = "postgres:///cell?host=db.example,copy.example&port=5432,6432"
    r = _drill(sandbox, "--postgres", LOOM_PG_DSN=serving)
    assert r.returncode == 1
    assert "names the host, port and database of LOOM_PG_DSN" in r.stderr
    assert _pg_calls(sandbox) == []


@pytest.mark.parametrize(
    ("serving", "drill"),
    [
        ("postgres:///cell?host=DB.example", "postgres://db.example/cell"),
        ("postgres://DB.example/cell", "postgres:///cell?host=DB.example"),
    ],
)
def test_the_host_matches_in_any_case_between_netloc_and_query(
    sandbox: Path, serving: str, drill: str
) -> None:
    r = _drill(sandbox, "--postgres", LOOM_PG_DSN=serving, LOOM_PG_DRILL_DSN=drill)
    assert r.returncode == 1
    assert "names the host, port and database of LOOM_PG_DSN" in r.stderr
    assert _pg_calls(sandbox) == []


def test_a_socket_dsn_without_a_user_prints_its_target_as_written(sandbox: Path) -> None:
    r = _drill(sandbox, "--postgres", LOOM_PG_DRILL_DSN="postgres:///cell?host=/run/PG")
    assert r.returncode == 0, r.stderr
    assert "  /run/PG:5432 database cell user default\n" in r.stdout


@pytest.mark.parametrize(
    "serving",
    [
        "postgres://app:pw@a.example:5432,b.example:5432/cell?target_session_attrs=read-write",
        "postgres://app:pw@db.example:port/cell",
    ],
)
def test_a_serving_dsn_the_strict_parser_refuses_does_not_block_the_drill(
    sandbox: Path, serving: str
) -> None:
    r = _drill(sandbox, "--postgres", LOOM_PG_DSN=serving)
    assert r.returncode == 0, r.stderr
    assert "every restored Postgres table matches the snapshot" in r.stdout


def test_the_copys_server_with_another_database_is_not_refused(sandbox: Path) -> None:
    r = _drill(sandbox, "--postgres", LOOM_PG_DSN="postgres://app:pw@copy.example:6432/other")
    assert r.returncode == 0, r.stderr
    assert "every restored Postgres table matches the snapshot" in r.stdout


def test_a_serving_dsn_that_is_not_a_uri_is_named(sandbox: Path) -> None:
    r = _drill(sandbox, "--postgres", LOOM_PG_DSN="host=db.example dbname=cell")
    assert r.returncode == 1
    assert "LOOM_PG_DSN is not a postgres:// or postgresql:// URI" in r.stderr
    assert "LOOM_PG_DRILL_DSN" not in r.stderr and _pg_calls(sandbox) == []


def test_a_role_that_cannot_see_other_roles_sessions_is_refused(sandbox: Path) -> None:
    r = _drill(sandbox, "--postgres", DRILL_PG_STATS="f")
    assert r.returncode == 1
    assert "GRANT pg_read_all_stats TO drill (or pg_monitor)" in r.stderr
    assert _tools(sandbox) == ["psql"] and "pg_has_role" in _sql(_pg_calls(sandbox)[0])
    assert not (sandbox / "argv").exists()


def test_another_client_on_the_target_is_refused(sandbox: Path) -> None:
    r = _drill(sandbox, "--postgres", DRILL_PG_OTHERS="pid 41 (role app, application 'loom')")
    assert r.returncode == 1
    assert "another session is connected to cell: pid 41 (role app" in r.stderr
    assert "restored copy or point-in-time clone" in r.stderr
    assert _tools(sandbox) == ["psql", "psql"] and not (sandbox / "argv").exists()


@pytest.mark.parametrize("missing", ["psql", "pg_dump", "pg_restore"])
def test_a_missing_postgres_tool_is_named(tmp_path: Path, sandbox: Path, missing: str) -> None:
    (sandbox / "bin" / missing).unlink()
    # Only what the drill needs before the check, so no installed client is found.
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("bash", "dirname", "jq"):
        (tools / name).symlink_to(shutil.which(name) or name)
    r = run_drill(sandbox, "--postgres", path=str(tools), **_pg_env(sandbox, {}))
    assert r.returncode == 1 and f"{missing} is required for --postgres" in r.stderr


@pytest.mark.parametrize(
    ("env", "messages", "drops_scratch"),
    [
        (
            {"DRILL_PG_DUMP_RC": "1"},
            ["pg_dump failed (exit 1)", "pg_dump: error: dump failed"],
            False,
        ),
        (
            {"DRILL_PG_RESTORE_RC": "1"},
            ["pg_restore failed (exit 1)", "pg_restore: error: restore failed"],
            True,
        ),
        (
            {"DRILL_PG_SHORT": "tenancy"},
            ["1 Postgres tables restored a row count other", "tenancy", "restored=2 snapshot=3"],
            True,
        ),
        (
            {"DRILL_PG_LOST": "scope_generations"},
            [
                "1 Postgres tables restored a row count other",
                "scope_generations",
                "restored=missing snapshot=3",
            ],
            True,
        ),
        ({"DRILL_PG_CREATE_FAILS": "1"}, ["the drill's role needs CREATEDB on the copy"], True),
    ],
)
def test_a_failed_postgres_stage_is_named_and_the_scratch_database_dropped(
    sandbox: Path, env: dict[str, str], messages: list[str], drops_scratch: bool
) -> None:
    """A failed pg_dump stops before the scratch database exists, so nothing is dropped."""
    r = _drill(sandbox, "--postgres", **env)
    assert r.returncode == 1
    assert [m for m in messages if m not in r.stderr] == [], r.stderr
    assert bool(_ran(sandbox, "DROP")) == drops_scratch
    last = _sql(_pg_calls(sandbox)[-1])
    assert (last == 'DROP DATABASE IF EXISTS "cell_drill" WITH (FORCE)') == drops_scratch


@pytest.mark.parametrize(
    "args", [("--postgres", "--full-restore"), ("--full-restore", "--postgres")]
)
def test_both_flags_in_either_order_run_both_stores(sandbox: Path, args: tuple[str, ...]) -> None:
    r = _drill(sandbox, *args)
    assert r.returncode == 0, r.stderr
    assert "every restored table matches the manifest" in r.stdout
    assert "every restored Postgres table matches the snapshot" in r.stdout
    assert "clickhouse restore: " in r.stdout and "postgres restore: " in r.stdout


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_during_pg_restore_still_drops_the_scratch_database(
    sandbox: Path, sig: signal.Signals
) -> None:
    env = drill_env(sandbox, **_pg_env(sandbox, {"DRILL_PG_RESTORE_HANG": "1"}))
    proc = subprocess.Popen(
        drill_argv(sandbox, "--postgres"),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while "pg_restore" not in _tools(sandbox):
            assert time.monotonic() < deadline and proc.poll() is None, proc.communicate()
            time.sleep(0.05)
        os.killpg(proc.pid, sig)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert proc.returncode == 128 + sig, err
    assert 'DROP DATABASE IF EXISTS "cell_drill" WITH (FORCE)' in _sql(_pg_calls(sandbox)[-1])
    assert "scratch database cell_drill dropped" in out
