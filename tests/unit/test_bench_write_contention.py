"""The namespace write-contention harness (`bench/write_contention.py`): its probes, its
reading of the Postgres log and its gate, on fixed inputs."""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import itertools
import json
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from bench import write_contention as wc
from server.core import lease_writes, pg
from server.memory.app import bulk_set
from server.memory.store import pg_memory, refusals

T0 = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
WINDOW = [T0, T0 + 60]
SOURCE = {"head": "a" * 40, "dirty": False, "diff_sha256": ""}
PORTS = [7961, 7962]
OIDS = {"memory_current": 16400, "scope_generations": 16412, "org_usage_counts": 16500}
PG_LOG_SETTINGS = {
    "log_lock_waits": "on",
    "deadlock_timeout": "200ms",
    "log_line_prefix": "%m [%p] ",
}
CHECKPOINT = "2026-01-01 00:00:10.000 UTC [100] LOG:  checkpoint starting: time\n"
# The wait `run` makes on its own advisory lock, which the report requires and leaves out.
CANARY = (
    "2026-01-01 00:00:59.200 UTC [140] LOG:  process 140 still waiting for ExclusiveLock on "
    f"advisory lock [16384,0,{wc.CANARY_LOCK},1] after 200.1 ms\n"
    "2026-01-01 00:00:59.500 UTC [140] LOG:  process 140 acquired ExclusiveLock on "
    f"advisory lock [16384,0,{wc.CANARY_LOCK},1] after 500.2 ms\n"
)
# A log of the window with no wait of the run's writes in it.
QUIET = CHECKPOINT + CANARY

LOG = """\
2025-12-31 23:59:59.900 UTC [120] LOG:  process 120 still waiting for ShareLock on transaction 2400 after 200.0 ms
2025-12-31 23:59:59.900 UTC [120] CONTEXT:  while locking tuple (0,1) in relation "scope_generations"
2026-01-01 00:00:00.200 UTC [126] LOG:  process 126 still waiting for ShareLock on transaction 2419 after 200.081 ms
2026-01-01 00:00:00.200 UTC [126] DETAIL:  Process holding the lock: 119. Wait queue: 126.
2026-01-01 00:00:00.200 UTC [126] CONTEXT:  while locking tuple (0,3) in relation "scope_generations"
2026-01-01 00:00:00.200 UTC [126] STATEMENT:  INSERT INTO loom.scope_generations ...
2026-01-01 00:00:00.250 UTC [127] LOG:  process 127 still waiting for ExclusiveLock on tuple (0,3) of relation 16412 of database 16384 after 200.3 ms
2026-01-01 00:00:00.250 UTC [127] DETAIL:  Process holding the lock: 126. Wait queue: 127.
2026-01-01 00:00:00.300 UTC [130] LOG:  process 130 still waiting for ExclusiveLock on advisory lock [16384,1,2,1] after 201.5 ms
2026-01-01 00:00:00.400 UTC [132] LOG:  process 132 still waiting for ShareLock on advisory lock [16384,0,9,1] after 200.4 ms
2026-01-01 00:00:00.665 UTC [126] LOG:  process 126 acquired ShareLock on transaction 2419 after 665.477 ms
2026-01-01 00:00:00.665 UTC [126] CONTEXT:  while locking tuple (0,3) in relation "scope_generations"
2026-01-01 00:00:00.700 UTC [131] LOG:  process 131 still waiting for ShareLock on transaction 2500 after 200.2 ms
2026-01-01 00:00:00.700 UTC [131] CONTEXT:  while updating tuple (4,1) in relation "memory_current"
2026-01-01 00:00:00.800 UTC [133] LOG:  process 133 still waiting for ShareLock on transaction 2510 after 200.6 ms
2026-01-01 00:00:00.800 UTC [133] CONTEXT:  while locking tuple (0,2) in relation "org_usage_counts"
"""


def test_each_logged_wait_in_the_window_has_its_relation_and_how_long_it_waited() -> None:
    lines = wc.in_window(LOG.splitlines(), WINDOW)
    waits = wc.lock_waits(lines, OIDS)
    assert [(w["relation"], w["ms"]) for w in waits] == [
        ("scope_generations", 665.477),  # ended: the acquired line's time
        ("scope_generations", 200.3),  # queued on the tuple lock: named by OID alone
        (None, 201.5),  # an advisory lock names no relation
        (None, 200.4),
        ("memory_current", 200.2),
        ("org_usage_counts", 200.6),  # still waiting when the log ends
    ]


@pytest.mark.parametrize(
    ("key", "logged"),
    [
        # hashtextextended of the refusal scopes of org00's and org01's user '-'
        (-2246650495076942488, "3771878215,712752488"),
        (5015292327918828384, "1167713740,3528981344"),
    ],
)
def test_an_advisory_key_reads_as_the_log_prints_it(key: int, logged: str) -> None:
    assert wc.advisory_key(key) == logged


def test_a_log_in_another_time_zone_is_refused() -> None:
    with pytest.raises(SystemExit, match="log_timezone"):
        wc.in_window([LOG.splitlines()[2].replace(" UTC ", " CET ")], WINDOW)


@pytest.mark.parametrize(
    "lines",
    [
        # `docker logs -t` puts its own stamp first.
        ["2026-01-01T00:00:00.200000000Z " + line for line in LOG.splitlines()],
        # log_line_prefix '%t [%p] ': no fraction of a second.
        [line.replace(".200 UTC", " UTC") for line in LOG.splitlines()[2:4]],
        [],
    ],
)
def test_a_log_with_no_stamped_line_is_refused(lines: list[str]) -> None:
    with pytest.raises(SystemExit, match="%m"):
        wc.in_window(lines, WINDOW)


def _report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    log: str | None,
    codes: dict[str, int],
    *,
    authority: str = "postgres",
    status: dict[str, int] | None = None,
    refusals: int | None = 0,
    load: float = 12.0,
    stall: float | None = 0.5,
    stall_unread: str | None = None,
    log_settings: dict[str, str] | None = None,
    pg_probes: bool | None = None,
    gets: dict[str, int] | None = None,
    get_status: dict[str, int] | None = None,
    codes_4xx: dict[str, dict[str, int]] | None = None,
    extra_ops: dict[str, dict[str, int]] | None = None,
    source: dict[str, Any] | None = None,
    server_sources: list[list[tuple[float, dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    source = source or SOURCE
    if server_sources is None:
        server_sources = [[(T0 - 10, source)] for _ in PORTS]
    if pg_probes is None:
        pg_probes = authority == "postgres"
    if log_settings is None:
        log_settings = PG_LOG_SETTINGS if authority == "postgres" else {}
    run: dict[str, Any] = {
        "authority": authority,
        "mode": "users",
        "source": source,
        "processes": 2,
        "ports": PORTS,
        "window": WINDOW,
        "requests": 300,
        "rps": 3.3,
        "host_load_1m_max": load,
        "host_cores": 32,
        "host_memory_stall_pct_max": stall,
        "host_memory_stall_unread": stall_unread,
        "clickhouse_memory_refusals": refusals,
        "deletes": {"tombstoned": 3, "missed": 1, "failed": 0},
        "gets": gets or {"found": 100, "missed": 0, "failed": 0},
        "relation_oids": OIDS if authority == "postgres" else {},
        "pg_log_settings": log_settings,
        "refusal_locks": {"1,2": "org00/-"},
        "ops": {
            "memory.set": {
                "calls": 200,
                "status": status or {"200": 199, "503": 1},
                "codes_5xx": codes,
                "codes_4xx": {},
            },
            "memory.get": {
                "calls": 100,
                "status": get_status or {"200": 100},
                "codes_5xx": {},
                "codes_4xx": {},
            },
        },
    }
    for op, op_status in (extra_ops or {}).items():
        run["ops"][op] = {
            "calls": sum(op_status.values()),
            "status": op_status,
            "codes_5xx": {},
            "codes_4xx": {},
        }
    for op, op_codes in (codes_4xx or {}).items():
        run["ops"][op]["codes_4xx"] = op_codes
    probes = [
        {"t": T0 + 1, "kind": "commit", "hold_ms": 4.0, "error": None},
        {"t": T0 + 2, "kind": "commit", "hold_ms": 9.0, "error": "AdmissionMoved"},
        {"t": T0 + 3, "kind": "commit", "hold_ms": 9.0, "error": "RefusalLocked"},
        {"t": T0 + 4, "kind": "send", "hold_ms": 120.0, "error": None},
        {"t": T0 + 4, "kind": "send_fence", "hold_ms": 130.0, "error": None},
        {"t": T0 + 5, "kind": "bulk_call", "passes": 2, "ok": True},
        {"t": T0 - 5, "kind": "commit", "hold_ms": 900.0, "error": "AdmissionMoved"},  # load
    ]
    # Only a Postgres transaction times a commit or a send's heads.
    if not pg_probes:
        probes = [p for p in probes if p["kind"] not in wc.PG_PROBES]
    (tmp_path / "run.json").write_text(json.dumps(run))
    probe_files = []
    for i, lines in enumerate(server_sources):
        # File i is of the server on the run's port i unless its stamp names another.
        port = PORTS[i] if i < len(PORTS) else None
        stamped = [{"t": t, "kind": "source", "port": port, **stamp} for t, stamp in lines]
        path = tmp_path / f"probe_{i}.jsonl"
        # The first file holds the probes of the window; every file holds its server starts.
        records = sorted(stamped + (probes if i == 0 else []), key=lambda r: r["t"])
        path.write_text("\n".join(json.dumps(r) for r in records))
        probe_files.append(path)
    pg_log = None
    if log is not None:
        pg_log = tmp_path / "pg.log"
        pg_log.write_text(log)
    args = argparse.Namespace(run=tmp_path / "run.json", probe=probe_files, pg_log=pg_log)
    wc.report(args)
    out: dict[str, Any] = json.loads(capsys.readouterr().out)
    return out


def test_a_run_under_the_bars_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = _report(tmp_path, capsys, QUIET, {"PROJECTION_BEHIND": 1})
    assert out["pg_log_lines_read"] == 3
    assert out["lock_waits_over_200ms"] == {}
    assert out["share_503_pct"] == {"memory.set": 0.5, "memory.get": 0.0}
    # Only the run's window counts: the load's commit is left out.
    assert out["commits_rolled_back"]["commit"] == {
        "of": 3,
        "by_error": {"AdmissionMoved": 1, "RefusalLocked": 1},
    }
    assert out["commit_hold_ms"]["max"] == 9.0
    assert out["send_head_lock_hold_ms"]["max"] == 120.0
    assert out["send_fence_hold_ms"]["max"] == 130.0
    assert out["bulk_returns_to_verdicts"] == {"1": 1}
    assert out["gets"] == {"found": 100, "missed": 0, "failed": 0}
    assert out["source"] == SOURCE
    assert out["server_sources"] == {
        str(tmp_path / f"probe_{i}.jsonl"): {"t": T0 - 10, "kind": "source", "port": port, **SOURCE}
        for i, port in enumerate(PORTS)
    }
    assert out["gate"]["no_missed_get"] is True and out["gate"]["no_4xx"] is True
    assert out["gate"]["passed"] is True


def test_a_contended_write_or_a_long_wait_on_a_gated_table_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, QUIET, {"ADMISSION_CONTENDED": 1})
    assert out["gate"]["no_admission_contended"] is False and out["gate"]["passed"] is False
    out = _report(tmp_path, capsys, LOG + CANARY, {})
    assert out["lock_waits_over_200ms"] == {
        "scope_generations": 2,
        "ExclusiveLock on the refusal lock of user org00/-": 1,
        "ShareLock on advisory lock [16384,0,9,1]": 1,  # not a refusal lock: as logged
        "memory_current": 1,
        "org_usage_counts": 1,
    }
    assert out["gated_lock_wait_ms"]["n"] == 4
    assert out["gate"]["no_gated_lock_wait"] is False and out["gate"]["passed"] is False


def test_a_postgres_run_without_its_log_gives_no_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, None, {})
    assert out["gate"]["no_gated_lock_wait"] is False and out["gate"]["passed"] is False


def test_a_postgres_log_without_the_runs_own_wait_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match="own advisory lock"):
        _report(tmp_path, capsys, CHECKPOINT, {})


@pytest.mark.parametrize(
    ("status", "refusals", "load", "stall", "failed"),
    [
        ({"200": 199, "500": 1}, 0, 12.0, 0.5, "no_other_5xx"),
        ({"200": 199, "transport": 1}, 0, 12.0, 0.5, "no_transport_error"),
        (None, 3, 12.0, 0.5, "clickhouse_unsaturated"),
        (None, None, 12.0, 0.5, "clickhouse_unsaturated"),  # the count failed
        (None, 0, 32.0, 0.5, "host_unsaturated"),  # as much runnable work as cores
        (None, 0, 12.0, 5.0, "host_unsaturated"),  # swapping
    ],
)
def test_another_failure_or_a_saturated_store_or_host_gives_no_pass(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: dict[str, int] | None,
    refusals: int | None,
    load: float,
    stall: float | None,
    failed: str,
) -> None:
    out = _report(
        tmp_path, capsys, QUIET, {}, status=status, refusals=refusals, load=load, stall=stall
    )
    assert out["gate"][failed] is False and out["gate"]["passed"] is False


def test_a_clickhouse_only_run_is_judged_on_its_answers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, None, {}, authority="clickhouse")
    assert out["lock_waits_over_200ms"] == {} and out["pg_log_lines_read"] is None
    assert out["bulk_returns_to_verdicts"] is None
    assert out["send_fence_hold_ms"]["n"] == 1
    assert "no_gated_lock_wait" not in out["gate"] and out["gate"]["passed"] is True
    out = _report(tmp_path, capsys, None, {"ADMISSION_CONTENDED": 1}, authority="clickhouse")
    assert out["gate"]["passed"] is False


@pytest.mark.parametrize(
    "log_settings",
    [
        {**PG_LOG_SETTINGS, "log_lock_waits": "off"},
        {**PG_LOG_SETTINGS, "deadlock_timeout": "1s"},
        {**PG_LOG_SETTINGS, "log_line_prefix": "%t "},
        {},  # a run that did not record them
    ],
)
def test_a_postgres_run_logged_in_a_way_the_report_cannot_read_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], log_settings: dict[str, str]
) -> None:
    with pytest.raises(SystemExit, match="the run's Postgres had"):
        _report(tmp_path, capsys, QUIET, {}, log_settings=log_settings)


@pytest.mark.parametrize(("authority", "pg_probes"), [("postgres", False), ("clickhouse", True)])
def test_a_run_labelled_with_another_authority_than_its_servers_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], authority: str, pg_probes: bool
) -> None:
    with pytest.raises(SystemExit, match="LOOM_STORAGE_AUTHORITY"):
        _report(tmp_path, capsys, QUIET, {}, authority=authority, pg_probes=pg_probes)


class Refused(Exception):
    pass


async def test_the_probes_time_a_rolled_back_commit_and_a_send_with_its_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stand-ins that call each other the way the real ones do, through the module
    # attributes the probes replace.
    @asynccontextmanager
    async def transaction() -> AsyncIterator[str]:
        yield "conn"

    @asynccontextmanager
    async def fenced_many(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield lambda uncertain: None

    async def lock_postgres(*args: Any, **kwargs: Any) -> None:
        pass

    async def heads_on_connection(*args: Any, **kwargs: Any) -> dict[Any, Any]:
        return {}

    async def commit_versions(*args: Any, **kwargs: Any) -> None:
        async with pg.transaction() as conn:
            await refusals.lock_postgres(conn, [])
            raise Refused

    @asynccontextmanager
    async def publication(*args: Any, embeddings: bool = False) -> AsyncIterator[list[Any]]:
        async with lease_writes.fenced_many([]), pg.transaction() as conn:
            await refusals.lock_postgres(conn, [])
            if embeddings:
                await pg_memory.heads_on_connection(conn, [], lock=True)
            yield []

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(lease_writes, "fenced_many", fenced_many)
    monkeypatch.setattr(refusals, "lock_postgres", lock_postgres)
    monkeypatch.setattr(refusals, "publication", publication)
    monkeypatch.setattr(pg_memory, "heads_on_connection", heads_on_connection)
    monkeypatch.setattr(pg_memory, "commit_versions", commit_versions)
    # Not called here: set so that the end of the test puts them back.
    monkeypatch.setattr(bulk_set, "_bulk_set_once", bulk_set._bulk_set_once)
    monkeypatch.setattr(bulk_set, "_write_batch", bulk_set._write_batch)
    path = tmp_path / "p.jsonl"
    with path.open("a") as out:
        wc.install_probes(out)
        with pytest.raises(Refused):
            await pg_memory.commit_versions([], [])
        async with refusals.publication(None, [], embeddings=True):
            pass
        async with refusals.publication(None, []):  # a send with no vectors: not timed
            pass
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(r["kind"], r["error"]) for r in records] == [
        ("commit", "Refused"),
        ("send", None),
        ("send_fence", None),
    ]


# --- the load and the run, against a fake server ----------------------------------------------

STAMP = {"head": "f" * 40, "dirty": True, "diff_sha256": "e" * 64}
PSI = (
    "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
    "full avg10=1.50 avg60=0.00 avg300=0.00 total=0\n"
)


class FakeServer:
    """Stands in for wc.Clients: keeps the rows memory.bulk_set, memory.set and memory.pin
    wrote as (org, namespace, user id or '-', key), and answers gets from them."""

    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self.capsys = capsys
        self.rows: set[tuple[str, str, str, str]] = set()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.values: dict[tuple[str, str, str], str] = {}
        self.latency: dict[str, list[float]] = {}
        # Entries answered version 0 with this verdict and not stored.
        self.refused: dict[tuple[str, str, str], str] = {}
        # Namespaces whose first memory.bulk_set stores its rows and loses its answer.
        self.lost: set[tuple[str, str]] = set()
        self.get_answers: list[dict[str, Any]] = []
        self.stderr_at_first_call: str | None = None

    def summary(self) -> dict[str, Any]:
        return {}

    async def call(self, op: str, body: dict[str, Any]) -> Any:
        await asyncio.sleep(0)
        if self.stderr_at_first_call is None:
            self.stderr_at_first_call = self.capsys.readouterr().err
        self.calls.append((op, body))
        org, ns, user = body["org"], body["namespace"], body.get("user_id", "-")
        if op == "memory.bulk_set":
            written = []
            for e in body["entries"]:
                row = (org, ns, user, e["memory_key"])
                verdict = self.refused.get((org, ns, e["memory_key"]))
                if verdict or row in self.rows:  # refused, or a restatement of a stored row
                    written.append(
                        {
                            "memory_key": e["memory_key"],
                            "version": 0,
                            **({"conflict_verdict": verdict} if verdict else {}),
                        }
                    )
                    continue
                self.rows.add(row)
                self.values[org, ns, e["memory_key"]] = e["value"]
                written.append({"memory_key": e["memory_key"], "version": 1})
            if (org, ns) in self.lost:
                self.lost.discard((org, ns))
                return {"detail": "ReadError"}
            return {"written": written}
        if op == "memory.bulk_get":
            keys = body["memory_keys"]
            found = {k: {"found": True} for k in keys if (org, ns, user, k) in self.rows}
            return {"results": found, "missing": [k for k in keys if k not in found]}
        if op == "memory.get":
            if self.get_answers:
                return self.get_answers.pop(0)
            return {"found": (org, ns, user, body["memory_key"]) in self.rows}
        if op in ("memory.set", "memory.pin"):
            self.rows.add((org, ns, user, body["memory_key"]))
            return {"version": 1}
        if op == "memory.delete":
            row = (org, ns, user, body["memory_key"])
            gone = row in self.rows
            self.rows.discard(row)
            return {"tombstoned": gone}
        return {}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> FakeServer:
    fake = FakeServer(capsys)

    @asynccontextmanager
    async def clickhouse() -> AsyncIterator[None]:
        yield None

    async def nothing(*args: Any) -> None:
        return None

    async def no_refusals(*args: Any) -> int:
        return 0

    monkeypatch.setattr(wc, "Clients", lambda ports: fake)
    monkeypatch.setattr(wc, "_clickhouse", clickhouse)
    monkeypatch.setattr(wc, "own_stores", nothing)
    monkeypatch.setattr(wc, "_memory_refusals", no_refusals)
    monkeypatch.setattr(wc, "_source", lambda: STAMP)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    # A clock that moves 1 ms each time it is read: a run of 0.3 s sends the same calls
    # however busy the host is.
    ticks = itertools.count()
    monkeypatch.setattr(wc, "time", SimpleNamespace(time=lambda: T0 + next(ticks) / 1000))
    return fake


async def _load_and_run(
    server: FakeServer, tmp_path: Path, mode: str = "users", seconds: float = 0.3
) -> dict[str, Any]:
    await wc._load(argparse.Namespace(ports=[1]))
    server.capsys.readouterr()
    server.stderr_at_first_call = None
    out = tmp_path / "run.json"
    await wc._run(
        argparse.Namespace(ports=[1], mode=mode, seconds=seconds, clients=2, seed=1, out=out)
    )
    run: dict[str, Any] = json.loads(out.read_text())
    return run


@pytest.mark.parametrize("mode", ["users", "dash"])
async def test_each_get_reads_a_key_as_the_user_that_wrote_it(
    server: FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(wc, "memory_stall_pct", functools.partial(_psi, tmp_path))
    run = await _load_and_run(server, tmp_path, mode)
    gets = [body for op, body in server.calls if op == "memory.get"]
    assert gets
    for body in gets:
        user = body.get("user_id", "-")
        assert user == wc.seed_writer(body["org"], body["namespace"], body["memory_key"])
    assert run["gets"] == {"found": len(gets), "missed": 0, "failed": 0}
    assert run["source"] == STAMP and run["ports"] == [1]
    assert run["host_memory_stall_unread"] is None
    assert "host memory stall not read" not in (server.stderr_at_first_call or "")


_real_memory_stall_pct = wc.memory_stall_pct


def _psi(tmp_path: Path) -> tuple[float | None, str]:
    path = tmp_path / "psi"
    path.write_text(PSI)
    return _real_memory_stall_pct(path)


async def test_a_run_without_a_stall_reading_says_why_before_it_starts(
    server: FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = tmp_path / "absent"
    monkeypatch.setattr(wc, "memory_stall_pct", functools.partial(_real_memory_stall_pct, absent))
    run = await _load_and_run(server, tmp_path, seconds=0.1)
    reason = f"{absent}: No such file or directory"
    assert run["host_memory_stall_unread"] == reason
    assert run["host_memory_stall_pct_max"] is None
    said = f"host memory stall not read ({reason}): this run can give no verdict"
    assert said in (server.stderr_at_first_call or "")


async def test_a_run_whose_code_changed_while_its_clients_ran_is_not_written(
    server: FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wc, "memory_stall_pct", functools.partial(_psi, tmp_path))
    stamps = iter([STAMP, {**STAMP, "diff_sha256": "d" * 64}])
    monkeypatch.setattr(wc, "_source", lambda: next(stamps))
    with pytest.raises(SystemExit, match="changed while the run's clients ran"):
        await _load_and_run(server, tmp_path, seconds=0.1)
    assert not (tmp_path / "run.json").exists()


async def test_the_load_refuses_a_seed_it_cannot_read_back(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.refused[("org01", "main", "k/0003")] = "merge"
    with pytest.raises(SystemExit) as refused:
        await wc._load(argparse.Namespace(ports=[1]))
    said = str(refused.value)
    assert "org01/main" in said and "user u0" in said
    assert 'k/0003 {"version": 0, "conflict_verdict": "merge"}' in said


async def test_a_seed_stored_before_a_lost_answer_reads_back(server: FakeServer) -> None:
    server.lost.add(("org02", "team00"))
    await wc._load(argparse.Namespace(ports=[1]))
    sent = [b for op, b in server.calls if op == "memory.bulk_set" and b["org"] == "org02"]
    assert sum(b["namespace"] == "team00" for b in sent) == 2  # the retry restated them


async def test_each_seed_value_starts_with_its_key(server: FakeServer) -> None:
    await wc._load(argparse.Namespace(ports=[1]))
    assert len(server.values) == 2000 + 20 * 12
    assert all(value.startswith(f"{key}: ") for (_, _, key), value in server.values.items())
    readbacks = [b for op, b in server.calls if op == "memory.bulk_get"]
    assert len(readbacks) == 32


def test_a_seed_writer_is_the_user_id_the_load_seeds_it_under() -> None:
    assert wc.seed_writer("org00", "main", "fact/07/042") == "u2"
    assert wc.seed_writer("org00", "team01", "k/0003") == "u0"
    assert wc.seed_writer("org03", "main", "k/0019") == "u0"


async def test_a_get_answer_without_found_is_failed(
    server: FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wc, "memory_stall_pct", functools.partial(_psi, tmp_path))
    # A 5xx with a body that is not JSON reads as {}; a refusal carries `detail`.
    server.get_answers = [{}, {"detail": {"code": "BACKEND_UNAVAILABLE"}}]
    run = await _load_and_run(server, tmp_path)
    assert run["gets"]["failed"] == 2 and run["gets"]["missed"] == 0


async def test_a_4xx_code_is_recorded() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        detail = {"code": "PINNED_CONFLICT", "message": "close to a pinned row"}
        return httpx.Response(409, json={"detail": detail})

    clients = wc.Clients([1])
    clients.http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    await clients.call("memory.set", {})
    await clients.http.aclose()
    summary = clients.summary()["memory.set"]
    assert summary["status"] == {"409": 1}
    assert summary["codes_4xx"] == {"PINNED_CONFLICT": 1} and summary["codes_5xx"] == {}


# --- the gates the get counts and the 4xx answers feed ----------------------------------------


@pytest.mark.parametrize("authority", ["postgres", "clickhouse"])
def test_a_missed_get_fails_the_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], authority: str
) -> None:
    out = _report(
        tmp_path,
        capsys,
        QUIET if authority == "postgres" else None,
        {},
        authority=authority,
        gets={"found": 99, "missed": 1, "failed": 0},
    )
    assert out["gets"]["missed"] == 1
    assert out["gate"]["no_missed_get"] is False and out["gate"]["passed"] is False


@pytest.mark.parametrize("code", ["422", "404", "429"])
def test_a_rejected_get_fails_the_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], code: str
) -> None:
    out = _report(
        tmp_path,
        capsys,
        QUIET,
        {},
        get_status={"200": 99, code: 1},
        gets={"found": 99, "missed": 0, "failed": 1},
    )
    gate = out["gate"]
    assert gate["no_missed_get"] and gate["no_other_5xx"] and gate["no_transport_error"]
    assert gate["no_4xx"] is False and gate["passed"] is False


@pytest.mark.parametrize(
    ("op", "status", "codes_4xx", "passes"),
    [
        ("memory.set", {"200": 199, "422": 1}, {"VALIDATION": 1}, False),
        ("memory.set", {"200": 199, "409": 1}, {"PINNED_CONFLICT": 1}, True),
        ("memory.pin", {"200": 19, "409": 1}, {"PINNED_CONFLICT": 1}, True),
        ("memory.set", {"200": 199, "409": 1}, {"PRECONDITION_FAILED": 1}, False),
        ("memory.get", {"200": 99, "409": 1}, {"PINNED_CONFLICT": 1}, False),
    ],
)
def test_only_a_pinned_conflict_of_a_write_is_an_allowed_4xx(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    op: str,
    status: dict[str, int],
    codes_4xx: dict[str, int],
    passes: bool,
) -> None:
    kwargs: dict[str, Any] = {"codes_4xx": {op: codes_4xx}}
    if op == "memory.set":
        kwargs["status"] = status
    elif op == "memory.get":
        kwargs["get_status"] = status
    else:
        kwargs["extra_ops"] = {op: status}
    out = _report(tmp_path, capsys, QUIET, {}, **kwargs)
    assert out["gate"]["no_4xx"] is passes and out["gate"]["passed"] is passes
    assert out["pinned_conflicts"] == ({op: 1} if passes and "409" in status else {})


@pytest.mark.parametrize("key", ["gets", "source", "ports"])
def test_a_run_without_gets_source_or_ports_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], key: str
) -> None:
    run = {"window": WINDOW, "gets": {}, "source": SOURCE, "ports": PORTS}
    del run[key]
    (tmp_path / "run.json").write_text(json.dumps(run))
    args = argparse.Namespace(run=tmp_path / "run.json", probe=[], pg_log=None)
    with pytest.raises(SystemExit, match=f"`{key}`"):
        wc.report(args)


@pytest.mark.parametrize(
    ("unread", "reason"),
    [
        ("/proc/pressure/memory: No such file or directory", None),
        (None, "the run recorded no memory stall"),
    ],
)
def test_a_run_without_a_stall_reading_gives_no_pass_and_says_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], unread: str | None, reason: str | None
) -> None:
    out = _report(tmp_path, capsys, QUIET, {}, stall=None, stall_unread=unread)
    assert out["gate"]["host_unsaturated"] is False and out["gate"]["passed"] is False
    assert out["host_unsaturated_reason"] == (reason or unread)


def test_a_host_without_pressure_stall_information_names_why(tmp_path: Path) -> None:
    path = tmp_path / "psi"
    assert wc.memory_stall_pct(path) == (None, f"{path}: No such file or directory")
    path.write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    assert wc.memory_stall_pct(path) == (None, f"{path}: 1 line(s), no `full` line")
    path.write_text(PSI.splitlines()[0] + "\nfull\n")
    assert wc.memory_stall_pct(path) == (None, f"{path}: unreadable line 'full'")
    path.write_text(PSI.splitlines()[0] + "\nfull avg10=x\n")
    assert wc.memory_stall_pct(path) == (None, f"{path}: unreadable line 'full avg10=x'")
    path.write_text(PSI)
    assert wc.memory_stall_pct(path) == (1.5, "")


# --- the code a run and its servers ran -------------------------------------------------------

OTHER = {"head": "b" * 40, "dirty": False, "diff_sha256": ""}


@pytest.mark.parametrize(
    ("server_sources", "refusal"),
    [
        ([[(T0 - 10, SOURCE)], [(T0 - 10, OTHER)]], "the servers ran"),
        (
            [[(T0 - 10, SOURCE)], [(T0 - 10, {**SOURCE, "dirty": True, "diff_sha256": "c" * 64})]],
            "the servers ran",
        ),
        ([[(T0 - 10, SOURCE)], []], "start `serve`"),
        ([[(T0 - 10, SOURCE)], [(T0 - 10, SOURCE), (T0 + 30, SOURCE)]], "restarted inside"),
        # A server of the run with no probe file given: its build is never checked.
        ([[(T0 - 10, SOURCE)]], r"ports \[7961\], the run sent to \[7961, 7962\]"),
        # Two files of one server, none of the other.
        ([[(T0 - 10, SOURCE)], [(T0 - 10, {**SOURCE, "port": 7961})]], "one probe file per port"),
    ],
)
def test_a_report_whose_servers_ran_other_code_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    server_sources: list[list[tuple[float, dict[str, Any]]]],
    refusal: str,
) -> None:
    with pytest.raises(SystemExit, match=refusal):
        _report(tmp_path, capsys, QUIET, {}, server_sources=server_sources)


def test_the_server_start_before_the_window_is_the_one_that_served_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An older start, then the run's, then a restart for a later run on another build.
    lines = [(T0 - 20, OTHER), (T0 - 10, SOURCE), (T0 + 100, OTHER)]
    out = _report(tmp_path, capsys, QUIET, {}, server_sources=[lines, [(T0 - 10, SOURCE)]])
    assert out["server_sources"][str(tmp_path / "probe_0.jsonl")]["t"] == T0 - 10
    assert out["gate"]["passed"] is True


def test_a_stale_probe_file_of_another_port_is_refused_by_its_port(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A probe file left by an earlier 3-process run on another head, given with the run's.
    stale = [(T0 - 500, {**OTHER, "port": 7963})]
    with pytest.raises(SystemExit, match=r"ports \[7961, 7962, 7963\]"):
        _report(tmp_path, capsys, QUIET, {}, server_sources=[[(T0 - 10, SOURCE)]] * 2 + [stale])


def test_the_source_stamp_reads_fixed_git_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    diff, new, refuse = b"diff --git a/server/x.py b/server/x.py\n", b"", ""
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "n.py").write_bytes(b"x = 1\n")

    def git(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        assert kwargs == {"cwd": tmp_path, "capture_output": True, "timeout": 5, "check": False}
        if argv == ["git", "rev-parse", "HEAD"]:
            out = b"a" * 40 + b"\n"
        elif argv[1] == "diff":
            assert argv == ["git", "diff", "HEAD", "--binary", "--", *wc.STAMPED_PATHS]
            out = diff
        else:
            others = ["ls-files", "--others", "--exclude-standard", "-z"]
            assert argv == ["git", *others, "--", *wc.STAMPED_PATHS]
            out = new
        return SimpleNamespace(returncode=128 if refuse in argv else 0, stdout=out, stderr=b"no")

    monkeypatch.setattr(wc, "_root", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "run", git)
    assert wc._source() == {
        "head": "a" * 40,
        "dirty": True,
        "diff_sha256": hashlib.sha256(diff).hexdigest(),
    }
    new = b"server/n.py\0"
    assert wc._source()["diff_sha256"] == (
        hashlib.sha256(diff + b"\0server/n.py\0x = 1\n").hexdigest()
    )
    diff = new = b""
    assert wc._source() == {"head": "a" * 40, "dirty": False, "diff_sha256": ""}
    for refuse in ("rev-parse", "diff", "ls-files"):
        with pytest.raises(SystemExit, match=refuse):
            wc._source()


def _git(root: Path, *argv: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *argv],
        cwd=root,
        check=True,
        capture_output=True,
    )


def test_the_source_stamp_hashes_only_the_served_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = ["server/x.py", "schemas/m.sql", "bench/write_contention.py", "docs/r.md"]
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("one\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "c")
    monkeypatch.setattr(wc, "_root", lambda: tmp_path)
    clean = wc._source()
    assert clean["dirty"] is False and clean["diff_sha256"] == ""
    # A probe file, a run file and a results write-up serve nothing.
    (tmp_path / "probe_1.jsonl").write_text("{}\n")
    (tmp_path / "users.json").write_text("{}\n")
    (tmp_path / "docs/r.md").write_text("two\n")
    assert wc._source() == clean
    stamps = set()
    for name in files[:3]:
        (tmp_path / name).write_text("two\n")
        stamp = wc._source()
        assert stamp["dirty"] is True
        stamps.add(stamp["diff_sha256"])
    # A new module an edited file may import, and then an edit to it, change the stamp.
    (tmp_path / "server/new.py").write_text("one\n")
    stamps.add(wc._source()["diff_sha256"])
    (tmp_path / "server/new.py").write_text("two\n")
    stamps.add(wc._source()["diff_sha256"])
    # An editor's lock link points at no file: it is hashed by its target.
    (tmp_path / "server/.#x.py").symlink_to("user@host.1")
    stamps.add(wc._source()["diff_sha256"])
    (tmp_path / "server/.#x.py").unlink()
    (tmp_path / "server/.#x.py").symlink_to("user@host.2")
    stamps.add(wc._source()["diff_sha256"])
    assert len(stamps) == 7
    # A checkout inside the stamped code is listed as a directory: refused by name.
    (tmp_path / "server/inner").mkdir()
    _git(tmp_path / "server/inner", "init", "-q")
    with pytest.raises(SystemExit, match="server/inner/ is a git checkout inside this one"):
        wc._source()


def test_a_server_package_from_another_checkout_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server

    monkeypatch.setattr(server, "__file__", str(tmp_path / "server" / "__init__.py"))
    with pytest.raises(SystemExit, match=str(tmp_path)) as refused:
        wc._root()
    assert str(Path(wc.__file__).resolve().parents[1]) in str(refused.value)


@pytest.mark.parametrize("earlier", ["", '{"t": 1.0, "kind": "commit"}\n'])
def test_serve_stamps_its_source_before_uvicorn_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, earlier: str
) -> None:
    import uvicorn

    probe = tmp_path / "probe.jsonl"
    probe.write_text(earlier)
    order: list[str] = []
    seen: list[str] = []
    opened: list[Any] = []

    def source() -> dict[str, Any]:
        order.append("source")
        return STAMP

    def run(*args: Any, **kwargs: Any) -> None:
        order.append("uvicorn")
        seen.extend(probe.read_text().splitlines())

    monkeypatch.setattr(wc, "_source", source)
    monkeypatch.setattr(wc, "install_probes", opened.append)
    monkeypatch.setattr(uvicorn, "run", run)
    wc.serve(argparse.Namespace(probe=probe, port=1))
    opened[0].close()
    assert order == ["source", "uvicorn"]
    assert seen[: len(earlier.splitlines())] == earlier.splitlines()
    line = json.loads(seen[-1])
    assert line["kind"] == "source" and line["port"] == 1
    assert {k: line[k] for k in STAMP} == STAMP
