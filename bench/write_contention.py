"""Namespace write contention over several server processes, with one ClickHouse send slowed.

The mixed concurrent-write profile: eight closed-loop clients send `memory.get`,
`memory.set`, `memory.search`, `memory.bulk_set` (50 entries), `memory.delete`,
`memory.pin` and working-memory calls round-robin over several server processes, to five
orgs whose first namespace takes most of the writes. Each delete forgets a key the run
set. Mode `users` spreads the writes over 20 user ids; mode `dash` leaves every write's
user id at '-', so the writes of an org share one user scope, which a Postgres forget locks
whole. Free: the fake embedder and LLM.

- `serve` runs one server process with probes that append timed JSON lines to `--probe`:
  first its port, the git head of the code it serves and a hash of its uncommitted diff
  and new files under `server/`, `schemas/` and this harness, then how long each memory
  commit held its locks (from the refusal locks to the end of the transaction;
  `bulk_commit` for a `memory.bulk_set` commit) and the error it rolled back on, how long
  each search-document send held its KeeperMap fence and, under Postgres, its heads (from
  the head lock to the end of the transaction), and how many passes each
  `memory.bulk_set` call made through its verdicts (Postgres only).
- `slow-send` makes every insert into `loom.memory_embeddings` sleep `--ms` in a
  materialized view of a database of its own (`contention_probe`); `--ms 0` removes it.
  A search-document send inserts there while it holds its fence and heads.
- `load` seeds ~2,000 memories in `org00/main` under user ids u0-u4 and 20 under u0 in each
  other namespace, each value starting with its key, and reads every seed back.
- `run` drives the profile for `--seconds` and writes every answer's status and 4xx or 5xx
  code to `--out`, with its ports, git head and diff hash (it stops if the head or hash
  changes while its clients run), the deletes that tombstoned a key, the gets that found
  their row (each get reads a seeded key as the user id that seeded it, in both modes), the
  host's highest 1-minute load, its cores and its highest memory stall (the share of time
  its tasks all waited for memory) or why it could not read one, and the statements
  ClickHouse refused for memory in the run's window. Under Postgres it waits once on an
  advisory lock of its own past `deadlock_timeout`, so the window's log holds a wait the
  report must find, and records the key of each user scope's refusal lock, so the report
  names a wait on one.
- `report` reads a run and the probe lines and Postgres log lines of the run's window, and
  prints the gate: every op under 1% 503s, no other 5xx or dropped connection, no 4xx but
  the 409 `PINNED_CONFLICT` a set or pin close to a pinned row draws (counted apart), no get
  that missed its row, no `ADMISSION_CONTENDED`, no statement ClickHouse refused, a host
  load under its cores and a memory stall under 5% (a saturated host is no verdict), and
  under Postgres no lock wait over 200 ms on `memory_current`, `scope_generations` or
  `org_usage_counts`. It refuses a run that counted no gets or stamped no code, probe files
  that are not one per port of the run, a run whose servers ran another head or diff or
  restarted inside its window, a Postgres run whose server did not log with
  `log_lock_waits = on`, `deadlock_timeout = 200ms` and a `log_line_prefix` starting
  `%m [%p]` (`run` records them), a log with no line stamped that way or stamped outside
  UTC, a log without the run's own wait, and a run whose probes timed no Postgres
  transaction under Postgres or some under ClickHouse-only.

Under ClickHouse-only (`LOOM_STORAGE_AUTHORITY=clickhouse`) the same profile runs with no
Postgres: the slowed insert holds the search document's KeeperMap fence alone, and the
gate has no lock-wait bar.

`load`, `run` and `slow-send` refuse a ClickHouse holding memory of an org other than
`org00` to `org04`, the orgs the harness writes to: point it only at servers and stores
of your own.

    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py serve --port 7961 \\
        --probe /tmp/probe_7961.jsonl
    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py slow-send --ms 100
    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py load --ports 7961 7962
    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py run --ports 7961 7962 \\
        --mode users --seconds 90 --out /tmp/users.json
    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py report --run /tmp/users.json \\
        --probe /tmp/probe_7961.jsonl /tmp/probe_7962.jsonl --pg-log /tmp/pg.log
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import os
import random
import re
import statistics
import subprocess
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

import httpx

WORDS = (
    "deploy proxy cert rotate cache region shard replica index merge part ledger lease queue "
    "token grant policy budget invoice metric alert runbook rollback canary schema migration "
    "vector embedding chunk document search recall agent session user tenant namespace org"
).split()
# Namespaces per org: org00 has six, org04 one.
ORGS = {"org00": 6, "org01": 3, "org02": 2, "org03": 1, "org04": 1}
# The user ids of mode `users`.
USERS = [f"u{i}" for i in range(20)]
MAIN_KEYS = [f"fact/{b:02d}/{i:03d}" for b in range(20) for i in range(100)]
OPS = {
    "memory.get": 40,
    "memory.set": 20,
    "memory.search": 15,
    "memory.bulk_set": 2,
    "memory.delete": 4,
    "memory.pin": 2,
    "working_memory.set": 3,
    "working_memory.get": 3,
}
GATED_RELATIONS = ("memory_current", "scope_generations", "org_usage_counts")
# What the report parses: each wait past 200 ms, on a line led by `%m [%p]`.
PG_LOG_SETTINGS = {"log_lock_waits": "on", "deadlock_timeout": "200ms"}
PG_LOG_PREFIX = "%m [%p]"
# Probe records that only a Postgres transaction writes.
PG_PROBES = ("commit", "bulk_commit", "send")
# A host whose tasks all waited for memory this share of 10 seconds stalls every statement
# (it swaps): a run on it is no verdict, like one whose load reached the cores.
MEMORY_STALL_PCT_MAX = 5.0
# The advisory lock `run` waits on once in the window, so its log holds a wait to find.
CANARY_LOCK = 7_000_001
# A write close to a pinned row is refused 409 PINNED_CONFLICT, a correct answer: the run's
# pins and sets draw their values from one vocabulary.
PINNED_CONFLICT_OPS = ("memory.set", "memory.pin")
# What a run's stamp hashes: the code the servers serve, the migrations their stores were
# built from and the harness. A results write-up elsewhere does not change it.
STAMPED_PATHS = ("server", "schemas", "bench/write_contention.py")

# --- probes, inside a server process ---------------------------------------------------

_kind: ContextVar[str] = ContextVar("contention_kind", default="")
_held: ContextVar[dict[str, float] | None] = ContextVar("contention_held", default=None)
_passes: ContextVar[list[int] | None] = ContextVar("contention_passes", default=None)


def install_probes(out: TextIO) -> None:
    """Wrap the commit, the send and the batch's verdict passes to time them, one JSON
    line to `out` each."""
    from server.core import lease_writes, pg
    from server.memory.app import bulk_set
    from server.memory.store import pg_memory, refusals

    def emit(**record: Any) -> None:
        out.write(json.dumps({"t": round(time.time(), 3), **record}) + "\n")

    def held_ms(since: float) -> float:
        return round((time.monotonic() - since) * 1000, 1)

    def mark(what: str) -> None:
        held = _held.get()
        if held is not None:
            held.setdefault(what, time.monotonic())

    transaction = pg.transaction

    @asynccontextmanager
    async def timed_transaction() -> AsyncIterator[Any]:
        held: dict[str, float] = {}
        token = _held.set(held)
        error = None
        try:
            async with transaction() as conn:
                yield conn
        except BaseException as e:
            error = type(e).__name__
            raise
        finally:
            _held.reset(token)
            kind = _kind.get()
            since = held.get("heads" if kind == "send" else "refusals")
            if kind and since is not None:
                emit(kind=kind, hold_ms=held_ms(since), error=error)

    lock_postgres = refusals.lock_postgres

    async def marked_lock_postgres(*args: Any, **kwargs: Any) -> Any:
        mark("refusals")
        return await lock_postgres(*args, **kwargs)

    heads_on_connection = pg_memory.heads_on_connection

    async def marked_heads(*args: Any, **kwargs: Any) -> Any:
        found = await heads_on_connection(*args, **kwargs)
        if kwargs.get("lock"):
            mark("heads")
        return found

    commit_versions = pg_memory.commit_versions

    async def tagged_commit(*args: Any, **kwargs: Any) -> Any:
        token = _kind.set("bulk_commit" if _passes.get() is not None else "commit")
        try:
            return await commit_versions(*args, **kwargs)
        finally:
            _kind.reset(token)

    fenced_many = lease_writes.fenced_many

    @asynccontextmanager
    async def marked_fenced_many(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async with fenced_many(*args, **kwargs) as fence_mark:
            mark("fence")
            yield fence_mark

    publication = refusals.publication

    # Both authorities hold the send's fence from its admission to the end of its send.
    @asynccontextmanager
    async def tagged_publication(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        send = bool(kwargs.get("embeddings"))
        held: dict[str, float] = {}
        kind, holds = _kind.set("send" if send else ""), _held.set(held)
        error = None
        try:
            async with publication(*args, **kwargs) as admitted:
                yield admitted
        except BaseException as e:
            error = type(e).__name__
            raise
        finally:
            _held.reset(holds)
            _kind.reset(kind)
            if send and "fence" in held:
                emit(kind="send_fence", hold_ms=held_ms(held["fence"]), error=error)

    bulk_once = bulk_set._bulk_set_once

    async def counted_once(*args: Any, **kwargs: Any) -> Any:
        passes = _passes.get()
        if passes is not None:
            passes[0] += 1
        return await bulk_once(*args, **kwargs)

    write_batch = bulk_set._write_batch

    async def counted_batch(*args: Any, **kwargs: Any) -> Any:
        passes = [0]
        token = _passes.set(passes)
        ok = False
        try:
            result = await write_batch(*args, **kwargs)
            ok = True
            return result
        finally:
            _passes.reset(token)
            emit(kind="bulk_call", passes=passes[0], ok=ok)

    pg.transaction = timed_transaction  # type: ignore[assignment]
    refusals.lock_postgres = marked_lock_postgres  # type: ignore[assignment]
    pg_memory.heads_on_connection = marked_heads  # type: ignore[assignment]
    pg_memory.commit_versions = tagged_commit  # type: ignore[assignment]
    lease_writes.fenced_many = marked_fenced_many  # type: ignore[assignment]
    refusals.publication = tagged_publication  # type: ignore[assignment]
    bulk_set._bulk_set_once = counted_once  # type: ignore[assignment]
    bulk_set._write_batch = counted_batch  # type: ignore[assignment]


def serve(args: argparse.Namespace) -> None:
    import uvicorn

    source = _source()
    probe = open(args.probe, "a", buffering=1)  # open for the process's life
    line = {"t": round(time.time(), 3), "kind": "source", "port": args.port, **source}
    probe.write(json.dumps(line) + "\n")
    install_probes(probe)
    uvicorn.run("server.main:app", host="127.0.0.1", port=args.port, loop="asyncio")


# --- the code a run and its servers ran ----------------------------------------------------


def _root() -> Path:
    """The checkout the `server` package is imported from, refused when it is not this
    harness's: a venv with an editable install of another checkout serves that one."""
    import server

    served = Path(server.__file__).resolve().parents[1]
    here = Path(__file__).resolve().parents[1]
    if served != here:
        raise SystemExit(
            f"`server` is imported from {served}, the harness runs from {here}: "
            f"set PYTHONPATH={here}"
        )
    return here


def _git(*argv: str) -> bytes:
    command = ["git", *argv]
    try:
        done = subprocess.run(command, cwd=_root(), capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SystemExit(f"`{' '.join(command)}` failed: {e}") from e
    if done.returncode:
        said = done.stderr.decode(errors="replace").strip()
        raise SystemExit(f"`{' '.join(command)}` failed: {said}")
    return bytes(done.stdout)


def _source() -> dict[str, Any]:
    """The git head of the code a run or a server ran and a hash of its uncommitted diff
    and new files under STAMPED_PATHS ('' when clean): a report refuses a run and servers
    that differ."""
    head = _git("rev-parse", "HEAD").decode().strip()
    diff = _git("diff", "HEAD", "--binary", "--", *STAMPED_PATHS)
    # A new module is served once an edited file imports it, so its content counts too.
    new = _git("ls-files", "--others", "--exclude-standard", "-z", "--", *STAMPED_PATHS)
    root = _root()
    for name in sorted(filter(None, new.split(b"\0"))):
        path = root / os.fsdecode(name)
        # As git stores it: a symlink, such as an editor's lock link, by its target.
        if path.is_symlink():
            content = os.fsencode(os.readlink(path))
        elif name.endswith(b"/"):
            raise SystemExit(f"{os.fsdecode(name)} is a git checkout inside this one: move it out")
        else:
            content = path.read_bytes()
        diff += b"\0" + name + b"\0" + content
    return {
        "head": head,
        "dirty": bool(diff),
        "diff_sha256": hashlib.sha256(diff).hexdigest() if diff else "",
    }


# --- the slowed send --------------------------------------------------------------------


@asynccontextmanager
async def _clickhouse() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        await ch.disconnect()


async def own_stores(ch: Any) -> None:
    """Refuse a ClickHouse that holds memory of an org the harness does not write to: it
    slows every vector insert on the server and writes to orgs `org00`..`org04`."""
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.memory WHERE org NOT IN {orgs:Array(String)}",
        {"orgs": list(ORGS)},
    )
    if row and row["n"]:
        raise SystemExit(
            f"this ClickHouse holds {row['n']} memory rows of other orgs: point the harness "
            "only at stores of its own"
        )


async def _slow_send(args: argparse.Namespace) -> None:
    async with _clickhouse() as ch:
        # Removing the probe's own database is safe on any store.
        if args.ms > 0:
            await own_stores(ch)
        await ch.execute("DROP TABLE IF EXISTS contention_probe.slow_send")
        if args.ms <= 0:
            await ch.execute("DROP DATABASE IF EXISTS contention_probe")
            return
        await ch.execute("CREATE DATABASE IF NOT EXISTS contention_probe")
        await ch.execute("CREATE TABLE IF NOT EXISTS contention_probe.sink (s UInt8) ENGINE = Null")
        # sleep() runs once for each inserted block, so each send waits about --ms.
        await ch.execute(
            "CREATE MATERIALIZED VIEW contention_probe.slow_send TO contention_probe.sink AS "
            f"SELECT sleep({args.ms / 1000:.3f}) AS s FROM loom.memory_embeddings"
        )


def advisory_key(key: int) -> str:
    """A bigint advisory lock's key as the Postgres log prints it: its high and low 32
    bits, unsigned."""
    return f"{(key >> 32) & 0xFFFFFFFF},{key & 0xFFFFFFFF}"


async def _postgres_facts() -> dict[str, Any]:
    """The gated tables' OIDs, since a wait queued on another waiter's tuple lock names its
    relation only by OID; the settings the server logs its lock waits with; and the key
    of each user scope's refusal lock (`refusals.lock_postgres`) as the log prints it."""
    import asyncpg

    from server.memory.store import refusals
    from server.settings import settings

    conn = await asyncpg.connect(settings.pg_dsn)
    try:
        oids = {
            name: await conn.fetchval("SELECT $1::text::regclass::oid", f"loom.{name}")
            for name in GATED_RELATIONS
        }
        log_settings = {
            name: await conn.fetchval("SELECT current_setting($1)", name)
            for name in [*PG_LOG_SETTINGS, "log_line_prefix"]
        }
        users = {
            refusals._scope("user_id", org, user): f"{org}/{user}"
            for org in ORGS
            for user in ["-", *USERS]
        }
        rows = await conn.fetch(
            "SELECT s, hashtextextended(s, 0) AS key FROM unnest($1::text[]) AS s", list(users)
        )
        refusal_locks = {advisory_key(row["key"]): users[row["s"]] for row in rows}
    finally:
        await conn.close()
    return {
        "relation_oids": oids,
        "pg_log_settings": log_settings,
        "refusal_locks": refusal_locks,
    }


async def _logged_wait() -> None:
    """Wait 500 ms on an advisory lock another connection holds: Postgres logs the wait
    at 200 ms, and a report that does not find it read no log of this run. A waiter the
    host first runs after the holder's 500 ms is granted the lock and logs nothing, so the
    report refuses that run."""
    import asyncpg

    from server.settings import settings

    holder = await asyncpg.connect(settings.pg_dsn)
    waiter = await asyncpg.connect(settings.pg_dsn)
    try:
        await holder.execute("SELECT pg_advisory_lock($1)", CANARY_LOCK)
        await waiter.execute("SET lock_timeout = '2s'")
        waiting = asyncio.create_task(waiter.execute("SELECT pg_advisory_lock($1)", CANARY_LOCK))
        await asyncio.sleep(0.5)
        await holder.execute("SELECT pg_advisory_unlock($1)", CANARY_LOCK)
        with suppress(asyncpg.LockNotAvailableError):
            await waiting
    finally:
        await waiter.close()
        await holder.close()


async def _memory_refusals(started: float, ended: float) -> int | None:
    """Statements ClickHouse refused for memory in the window: a run with any ran on a
    saturated ClickHouse and is no verdict. None when the count could not be read."""
    try:
        async with _clickhouse() as ch:
            await ch.execute("SYSTEM FLUSH LOGS query_log")
            row = await ch.query_one(
                "SELECT count() AS n FROM system.query_log WHERE exception_code = 241"
                " AND event_time BETWEEN toDateTime({a:Float64}) AND toDateTime({b:Float64}) + 1",
                {"a": started, "b": ended},
            )
    except Exception as e:  # noqa: BLE001 — a failed count must not lose the run
        print(f"memory refusals not counted: {e}", file=sys.stderr)
        return None
    return int(row["n"]) if row else 0


# --- the clients --------------------------------------------------------------------------


class Clients:
    def __init__(self, ports: list[int]) -> None:
        self.http = httpx.AsyncClient(timeout=300)
        self.ports = ports
        self.sent = 0
        self.latency: dict[str, list[float]] = {}
        self.status: dict[str, Counter[str]] = {}
        self.codes: dict[str, Counter[str]] = {}
        self.codes_4xx: dict[str, Counter[str]] = {}
        self.messages: dict[str, dict[str, set[str]]] = {}

    async def call(self, op: str, body: dict[str, Any]) -> Any:
        port = self.ports[self.sent % len(self.ports)]
        self.sent += 1
        started = time.perf_counter()
        try:
            r = await self.http.post(f"http://127.0.0.1:{port}/v1/{op}", json=body)
        except httpx.TransportError as e:
            # A connection a loaded server dropped is a failed answer, not a lost run.
            self.status.setdefault(op, Counter())["transport"] += 1
            return {"detail": type(e).__name__}
        finally:
            self.latency.setdefault(op, []).append((time.perf_counter() - started) * 1000)
        self.status.setdefault(op, Counter())[str(r.status_code)] += 1
        try:
            out = r.json()
        except ValueError:
            out = {}
        if r.status_code >= 400:
            detail = out.get("detail") if isinstance(out, dict) else None
            code = detail.get("code", "?") if isinstance(detail, dict) else str(detail)[:60]
            if r.status_code < 500:
                self.codes_4xx.setdefault(op, Counter())[code] += 1
            else:
                self.codes.setdefault(op, Counter())[code] += 1
                if isinstance(detail, dict):
                    said = self.messages.setdefault(op, {}).setdefault(code, set())
                    if len(said) < 3:
                        said.add(str(detail.get("message", ""))[:200])
        return out

    def summary(self) -> dict[str, Any]:
        out = {}
        for op, xs in sorted(self.latency.items()):
            xs = sorted(xs)
            out[op] = {
                "calls": len(xs),
                "p50_ms": round(xs[len(xs) // 2], 1),
                "p99_ms": round(xs[min(len(xs) - 1, int(len(xs) * 0.99))], 1),
                "max_ms": round(xs[-1], 1),
                "status": dict(self.status[op]),
                "codes_5xx": dict(self.codes.get(op, {})),
                "codes_4xx": dict(self.codes_4xx.get(op, {})),
                "messages_5xx": {
                    code: sorted(said) for code, said in self.messages.get(op, {}).items()
                },
            }
        return out


def _sentence(rng: random.Random, n: int = 14) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(n)).capitalize() + "."


def _ident(org: str, ns: str, user: str = "-") -> dict[str, Any]:
    body: dict[str, Any] = {"org": org, "namespace": ns, "agent": "fit"}
    if user != "-":
        body["user_id"] = user
    return body


def _namespaces(org: str) -> list[str]:
    return ["main"] + [f"team{j:02d}" for j in range(ORGS[org] - 1)]


def seed_writer(org: str, ns: str, key: str) -> str:
    """The user id the load seeds a key under, and so the one a get reads it as: bucket b
    of org00/main (`fact/{b:02d}/...`) as u{b % 5}, every other namespace as u0.

    A seed is never deleted. A set of its key by its seed writer rewrites it; one by another
    user id or at '-' writes another row, and one at '-' may mark the seed conflicted, which
    a get still serves."""
    if (org, ns) == ("org00", "main"):
        return f"u{int(key.split('/')[1]) % 5}"
    return "u0"


async def _load(args: argparse.Namespace) -> None:
    async with _clickhouse() as ch:
        await own_stores(ch)
    rng = random.Random(7)
    clients = Clients(args.ports)
    gate = asyncio.Semaphore(4)
    # What the load's memory.bulk_set answered for each seed, named when it does not read back.
    seeded: dict[tuple[str, str, str], dict[str, Any]] = {}

    async def bulk(org: str, ns: str, keys: list[str]) -> None:
        # A value that starts with its key is no restatement of another seed, so none is
        # merged into another or skipped as a duplicate of one.
        entries = [
            {"memory_key": k, "value": f"{k}: {_sentence(rng, rng.randint(8, 30))}"} for k in keys
        ]
        user = seed_writer(org, ns, keys[0])
        async with gate:
            for _ in range(10):
                out = await clients.call(
                    "memory.bulk_set", {**_ident(org, ns, user), "entries": entries}
                )
                if "detail" not in out:
                    keepers = out.get("identity_duplicates", {})
                    for r in out.get("written", []):
                        result = {k: r.get(k) for k in ("version", "conflict_verdict")}
                        if r["memory_key"] in keepers:
                            result["identity_duplicate_of"] = keepers[r["memory_key"]]
                        seeded[(org, ns, r["memory_key"])] = result
                    return
                await asyncio.sleep(1)
        raise SystemExit(f"load of {org}/{ns} kept failing: {out}")

    batches = [("org00", "main", MAIN_KEYS[b * 100 : (b + 1) * 100]) for b in range(20)]
    for org in ORGS:
        for ns in _namespaces(org):
            if (org, ns) != ("org00", "main"):
                batches.append((org, ns, [f"k/{i:04d}" for i in range(20)]))
    await asyncio.gather(*(bulk(org, ns, keys) for org, ns, keys in batches))
    # Every get of a run reads a seed: one that is not stored would read as a miss. A
    # version 0 does not tell, since a retry after a lost answer restates stored rows.
    for org, ns, keys in batches:
        user = seed_writer(org, ns, keys[0])
        out = await clients.call("memory.bulk_get", {**_ident(org, ns, user), "memory_keys": keys})
        if "detail" in out:
            raise SystemExit(f"the seeds of {org}/{ns} could not be read back: {out}")
        missing = [k for k in keys if k not in out.get("results", {})]
        if missing:
            said = ", ".join(f"{k} {json.dumps(seeded.get((org, ns, k)))}" for k in missing[:5])
            raise SystemExit(
                f"{len(missing)} seeds of {org}/{ns} as user {user} do not read back, "
                f"with what the load's memory.bulk_set answered: {said}"
            )
    print(json.dumps(clients.summary(), indent=1))


def memory_stall_pct(path: Path = Path("/proc/pressure/memory")) -> tuple[float | None, str]:
    """The share of the last 10 seconds in which every runnable task on the host waited
    for memory, from Linux's pressure stall information; without it, None and why."""
    try:
        lines = path.read_text().splitlines()
    except OSError as e:
        return None, f"{path}: {e.strerror or e}"
    if len(lines) < 2:
        return None, f"{path}: {len(lines)} line(s), no `full` line"
    try:
        return float(lines[1].split()[1].removeprefix("avg10=")), ""
    except (IndexError, ValueError):
        return None, f"{path}: unreadable line {lines[1]!r}"


async def _run(args: argparse.Namespace) -> None:
    from server.core import pg

    # A seed of its own each run: a repeated value would leave its key unchanged.
    seed = args.seed if args.seed is not None else time.time_ns() % 10**9
    rng = random.Random(seed)
    source = _source()
    dash = args.mode == "dash"
    orgs = list(ORGS)
    org_weights = [1 / (i + 1) for i in range(len(orgs))]
    clients = Clients(args.ports)
    counter = itertools.count()
    # The keys this run set, as (org, namespace, user id, key): each delete forgets one.
    written: list[tuple[str, str, str, str]] = []
    deletes: Counter[str] = Counter()
    gets: Counter[str] = Counter()
    async with _clickhouse() as ch:
        await own_stores(ch)
    pg_facts = await _postgres_facts() if pg.enabled() else {}
    started = time.time()
    stop = started + args.seconds

    def user(u: str) -> str:
        return "-" if dash else u

    def writer() -> str:
        return user(rng.choice(USERS))

    def stored_key(org: str, ns: str) -> str:
        if (org, ns) == ("org00", "main"):
            return rng.choice(MAIN_KEYS)
        return f"k/{rng.randint(0, 19):04d}"

    async def client() -> None:
        while time.time() < stop:
            op = rng.choices(list(OPS), list(OPS.values()))[0]
            org = rng.choices(orgs, org_weights)[0]
            main = org == "org00" and rng.random() < 0.7
            ns = "main" if main else rng.choice(_namespaces(org))
            i = next(counter)
            body: dict[str, Any]
            if op == "memory.get":
                # A seed is never deleted and stays readable whoever writes its key.
                key = stored_key(org, ns)
                body = {**_ident(org, ns, seed_writer(org, ns, key)), "memory_key": key}
            elif op == "memory.set":
                key = f"mixed/{seed}/{i}" if rng.random() < 0.5 else stored_key(org, ns)
                who = writer()
                body = {**_ident(org, ns, who), "memory_key": key, "value": _sentence(rng)}
            elif op == "memory.search":
                body = {**_ident(org, ns), "query": " ".join(rng.sample(WORDS, 4))}
            elif op == "memory.bulk_set":
                entries = [
                    {"memory_key": f"mixedbulk/{seed}/{i}/{j}", "value": _sentence(rng)}
                    for j in range(50)
                ]
                body = {**_ident(org, ns, writer()), "entries": entries}
            elif op == "memory.delete":
                if written:
                    org, ns, who, key = written.pop(rng.randrange(len(written)))
                else:  # nothing set yet: a miss, counted as one
                    who, key = writer(), f"mixed/{seed}/unset"
                body = {**_ident(org, ns, who), "memory_key": key}
            elif op == "memory.pin":
                body = {
                    **_ident(org, ns),
                    "memory_key": f"mixedpin/{seed}/{i}",
                    "value": _sentence(rng),
                }
            else:
                body = {**_ident(org, ns), "session_id": f"s{i % 7}", "block_key": "scratch"}
                if op == "working_memory.set":
                    body["content"] = _sentence(rng, 30)
            answer = await clients.call(op, body)
            if op == "memory.set" and key.startswith("mixed/") and "detail" not in answer:
                written.append((org, ns, who, key))
            elif op == "memory.delete":
                outcome = "tombstoned" if answer.get("tombstoned") else "missed"
                deletes["failed" if "detail" in answer else outcome] += 1
            elif op == "memory.get":
                # An answer with no `found` is a refusal or an unreadable body: failed.
                found = answer.get("found")
                gets["failed" if found is None else "found" if found else "missed"] += 1

    loads: list[float] = []
    stalls: list[float | None] = []
    unread: str | None = None  # the first reason a sample read no stall
    done = asyncio.Event()

    def sample_stall() -> None:
        nonlocal unread
        value, reason = memory_stall_pct()
        stalls.append(value)
        if reason and unread is None:
            unread = reason

    # Told before the clients start, so an operator need not wait out the run to learn it.
    sample_stall()
    if unread:
        print(
            f"host memory stall not read ({unread}): this run can give no verdict",
            file=sys.stderr,
        )

    async def sample_host() -> None:
        # A run on a saturated host is no verdict: sampled until the last answer.
        while not done.is_set():
            loads.append(os.getloadavg()[0])
            sample_stall()
            with suppress(TimeoutError):
                await asyncio.wait_for(done.wait(), 5)

    sampler = asyncio.create_task(sample_host())
    await asyncio.gather(*(client() for _ in range(args.clients)))
    done.set()
    await sampler
    if (now := _source()) != source:
        raise SystemExit(
            f"the code changed while the run's clients ran, from {_stamp(source)} to "
            f"{_stamp(now)}: take the run again"
        )
    if pg.enabled():
        await _logged_wait()
    ended = time.time()
    calls = sum(len(v) for v in clients.latency.values())
    out = {
        "authority": "postgres" if pg.enabled() else "clickhouse",
        "mode": args.mode,
        "seed": seed,
        "source": source,
        "processes": len(args.ports),
        "ports": args.ports,
        "clients": args.clients,
        "window": [started, ended],
        "requests": calls,
        "rps": round(calls / (ended - started), 1),
        "host_load_1m_max": round(max(loads), 1),
        "host_cores": os.cpu_count(),
        "host_memory_stall_pct_max": None if None in stalls else max(s or 0.0 for s in stalls),
        "host_memory_stall_unread": unread,
        "clickhouse_memory_refusals": await _memory_refusals(started, ended),
        "deletes": {k: deletes[k] for k in ("tombstoned", "missed", "failed")},
        "gets": {k: gets[k] for k in ("found", "missed", "failed")},
        **pg_facts,
        "ops": clients.summary(),
    }
    Path(args.out).write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


# --- the report ---------------------------------------------------------------------------

_STAMP = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+) (\S+) ")
_WAITING = re.compile(r"\[(\d+)\].*process \d+ still waiting for (.+?) after ([\d.]+) ms")
_ACQUIRED = re.compile(r"\[(\d+)\].*process \d+ acquired (.+?) after ([\d.]+) ms")
_RELATION = re.compile(r'(?:relation|index) "([\w.]+)"')
_RELATION_OID = re.compile(r"of relation (\d+)")
_ADVISORY = re.compile(r"(\w+) on advisory lock \[\d+,(\d+),(\d+),1\]")


def in_window(lines: list[str], window: list[float]) -> list[str]:
    """The log lines of the run's window, read from each entry's `%m` stamp; a line with
    no stamp continues the entry before it. A log with no stamped line is refused: read
    as one, it would hide every wait."""
    kept, keep, stamped = [], False, False
    for line in lines:
        if m := _STAMP.match(line):
            stamped = True
            if m[2] != "UTC":
                raise SystemExit(f"the Postgres log is in {m[2]}: set log_timezone = UTC")
            stamp = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=UTC)
            keep = window[0] <= stamp.timestamp() <= window[1]
        if keep:
            kept.append(line)
    if not stamped:
        raise SystemExit(
            "no line of the Postgres log starts with a `%m` stamp: pass the server's own "
            "output (`docker logs` without -t) with log_line_prefix starting '%m [%p]'"
        )
    return kept


def lock_waits(lines: list[str], oids: dict[str, int]) -> list[dict[str, Any]]:
    """Each lock wait the Postgres log reports past `deadlock_timeout`: its lock, its
    relation and how long it waited, from the `acquired` line when the wait ended in one.
    The relation is the one the lock names by OID (a wait queued behind another waiter on
    a tuple lock) or the CONTEXT line names (a wait on the holder's transaction); an
    advisory lock has none."""
    names = {str(oid): name for name, oid in oids.items()}
    waits: list[dict[str, Any]] = []
    open_by_pid: dict[str, dict[str, Any]] = {}
    last: dict[str, Any] | None = None
    for line in lines:
        if m := _WAITING.search(line):
            oid = _RELATION_OID.search(m[2])
            relation = names.get(oid[1]) if oid else None
            last = {"lock": m[2], "relation": relation, "ms": float(m[3])}
            waits.append(last)
            open_by_pid[m[1]] = last
        elif m := _ACQUIRED.search(line):
            wait = open_by_pid.pop(m[1], None)
            if wait is not None:
                wait["ms"] = float(m[3])
            last = None
        elif last is not None and "CONTEXT:" in line and (m := _RELATION.search(line)):
            last["relation"] = m[1].removeprefix("loom.").removesuffix("_pkey")
    return waits


def _lock_name(wait: dict[str, Any], refusal_locks: dict[str, str]) -> str:
    """The relation a wait was on or, for a user scope's refusal lock, that scope."""
    if wait["relation"]:
        return str(wait["relation"])
    m = _ADVISORY.search(wait["lock"])
    if m and (scope := refusal_locks.get(f"{m[2]},{m[3]}")):
        return f"{m[1]} on the refusal lock of user {scope}"
    return str(wait["lock"])


def _spread(xs: list[float]) -> dict[str, Any]:
    if not xs:
        return {"n": 0}
    xs = sorted(xs)
    return {
        "n": len(xs),
        "p50": round(statistics.median(xs), 1),
        "p99": round(xs[min(len(xs) - 1, int(len(xs) * 0.99))], 1),
        "max": round(xs[-1], 1),
    }


def _rolled_back(probes: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    commits = [p for p in probes if p["kind"] == kind]
    errors = Counter(p["error"] for p in commits if p["error"])
    return {"of": len(commits), "by_error": dict(errors.most_common())}


def _check_pg_logging(log_settings: dict[str, str]) -> None:
    """Refuse a run whose Postgres logged its lock waits in a way the report cannot read."""
    for name, want in PG_LOG_SETTINGS.items():
        if log_settings.get(name) != want:
            raise SystemExit(
                f"the run's Postgres had {name} = {log_settings.get(name)}: set {want}"
            )
    prefix = log_settings.get("log_line_prefix")
    if not (prefix or "").startswith(PG_LOG_PREFIX):
        raise SystemExit(
            f"the run's Postgres had log_line_prefix = {prefix!r}: start it with '{PG_LOG_PREFIX}'"
        )


def _stamp(source: dict[str, Any]) -> str:
    return f"{source['head']} {source['diff_sha256'] or 'clean'}"


def _server_source(path: str, records: list[dict[str, Any]], run: dict[str, Any]) -> dict[str, Any]:
    """The source line of the server start that wrote a probe file's lines of the run's
    window: the last one stamped before it. Servers restart between runs and append to
    the same file, so lines after the window are a later run's."""
    start, end = run["window"]
    sources = [r for r in records if r["kind"] == "source" and r["t"] <= end]
    if any(r["t"] >= start for r in sources):
        raise SystemExit(
            f"the servers of {path} restarted inside the run's window: its probes name no one build"
        )
    if not sources:
        raise SystemExit(
            f"{path} names no server start before the run: start `serve` on this build"
        )
    return sources[-1]


def _pinned_conflicts(op: str, o: dict[str, Any]) -> int:
    if op not in PINNED_CONFLICT_OPS:
        return 0
    return int(min(o["status"].get("409", 0), o["codes_4xx"].get("PINNED_CONFLICT", 0)))


def _rejected(op: str, o: dict[str, Any]) -> int:
    """An op's 4xx answers but the pinned conflicts its writes may draw."""
    n = sum(int(v) for s, v in o["status"].items() if s.isdigit() and 400 <= int(s) < 500)
    return n - _pinned_conflicts(op, o)


def report(args: argparse.Namespace) -> None:
    run = json.loads(Path(args.run).read_text())
    # A run taken before the harness counted its gets and stamped its code and ports cannot
    # pass a gate it was not measured for.
    for key in ("gets", "source", "ports"):
        if key not in run:
            raise SystemExit(f"the run records no `{key}`: take it again with this harness")
    start, end = run["window"]
    probes: list[dict[str, Any]] = []
    server_sources = {}
    for p in args.probe:
        records = [json.loads(line) for line in Path(p).read_text().splitlines()]
        server_sources[str(p)] = _server_source(str(p), records, run)
        probes += [r for r in records if start <= r["t"] <= end]
    # Ports before stamps: a stale file of another run is refused for what it is.
    served = sorted(s["port"] for s in server_sources.values())
    if served != sorted(run["ports"]):
        raise SystemExit(
            f"the probe files are of the servers on ports {served}, the run sent to "
            f"{sorted(run['ports'])}: pass one probe file per port of the run"
        )
    for path, source in server_sources.items():
        if _stamp(source) != _stamp(run["source"]):
            raise SystemExit(
                f"the servers ran {_stamp(source)}, the run {_stamp(run['source'])} ({path})"
            )
    postgres = run["authority"] == "postgres"
    # `run` labels the authority from its own environment: the probes show the servers'.
    if postgres != any(p["kind"] in PG_PROBES for p in probes):
        raise SystemExit(
            f"the run is labelled {run['authority']}, but its servers' probes timed "
            f"{'no Postgres transaction' if postgres else 'Postgres transactions'}: run "
            "`run` with the servers' LOOM_STORAGE_AUTHORITY"
        )
    if postgres:
        _check_pg_logging(run.get("pg_log_settings", {}))
    waits: list[dict[str, Any]] = []
    lines: list[str] | None = None
    if args.pg_log:
        lines = in_window(Path(args.pg_log).read_text().splitlines(), run["window"])
        canary = re.compile(rf"advisory lock \[\d+,0,{CANARY_LOCK},1\]")
        waits = lock_waits(lines, run.get("relation_oids", {}))
        if postgres and not any(canary.search(w["lock"]) for w in waits):
            raise SystemExit(
                "the Postgres log holds no wait of the run's own advisory lock: it is not "
                "the log of the run's Postgres, or it did not log lock waits"
            )
        waits = [w for w in waits if not canary.search(w["lock"])]
    ops = run["ops"]
    # A run whose host had as much runnable work as cores, or stalled on memory, timed the
    # host, not Loom.
    load, cores = run.get("host_load_1m_max"), run.get("host_cores")
    stall = run.get("host_memory_stall_pct_max")
    stall_unread = run.get("host_memory_stall_unread")
    unsaturated = (
        load is not None
        and cores is not None
        and load < cores
        and stall is not None
        and stall < MEMORY_STALL_PCT_MAX
    )
    shares = {op: round(100 * o["status"].get("503", 0) / o["calls"], 2) for op, o in ops.items()}
    statuses = [s for o in ops.values() for s, n in o["status"].items() if n]
    contended = sum(o["codes_5xx"].get("ADMISSION_CONTENDED", 0) for o in ops.values())
    pinned = {op: n for op, o in ops.items() if (n := _pinned_conflicts(op, o))}
    gated = [w for w in waits if w["relation"] in GATED_RELATIONS]
    calls = [p for p in probes if p["kind"] == "bulk_call"]
    out = {
        "authority": run["authority"],
        "mode": run["mode"],
        "source": run["source"],
        "server_sources": server_sources,
        "processes": run["processes"],
        "requests": run["requests"],
        "rps": run["rps"],
        "host_load_1m_max": run.get("host_load_1m_max"),
        "host_cores": cores,
        "host_memory_stall_pct_max": stall,
        "host_memory_stall_unread": stall_unread,
        "clickhouse_memory_refusals": run.get("clickhouse_memory_refusals"),
        "deletes": run["deletes"],
        "gets": run["gets"],
        "share_503_pct": shares,
        "slowest_call_ms": {op: o.get("max_ms") for op, o in ops.items()},
        "codes_5xx": {op: o["codes_5xx"] for op, o in ops.items() if o["codes_5xx"]},
        "codes_4xx": {op: o["codes_4xx"] for op, o in ops.items() if o["codes_4xx"]},
        "pinned_conflicts": pinned,
        "admission_contended": contended,
        "pg_log_lines_read": None if lines is None else len(lines),
        "lock_waits_over_200ms": dict(
            Counter(_lock_name(w, run.get("refusal_locks", {})) for w in waits)
        ),
        "gated_lock_wait_ms": _spread([w["ms"] for w in gated]),
        "commit_hold_ms": _spread([p["hold_ms"] for p in probes if p["kind"] == "commit"]),
        "bulk_commit_hold_ms": _spread(
            [p["hold_ms"] for p in probes if p["kind"] == "bulk_commit"]
        ),
        "send_fence_hold_ms": _spread([p["hold_ms"] for p in probes if p["kind"] == "send_fence"]),
        "send_head_lock_hold_ms": _spread([p["hold_ms"] for p in probes if p["kind"] == "send"]),
        "commits_rolled_back": {k: _rolled_back(probes, k) for k in ("commit", "bulk_commit")},
        # A batch under ClickHouse-only writes once and returns to no verdict.
        "bulk_returns_to_verdicts": dict(
            sorted(Counter(str(max(0, p["passes"] - 1)) for p in calls).items())
        )
        if postgres
        else None,
        "gate": {
            "under_1pct_503": all(s < 1 for s in shares.values()),
            "no_other_5xx": not any(s.isdigit() and int(s) >= 500 and s != "503" for s in statuses),
            "no_transport_error": "transport" not in statuses,
            "no_4xx": not any(_rejected(op, o) for op, o in ops.items()),
            "no_missed_get": run["gets"]["missed"] == 0,
            "no_admission_contended": contended == 0,
            "clickhouse_unsaturated": run.get("clickhouse_memory_refusals") == 0,
            "host_unsaturated": unsaturated,
        },
    }
    if stall is None:
        out["host_unsaturated_reason"] = stall_unread or "the run recorded no memory stall"
    if postgres:
        out["gate"]["no_gated_lock_wait"] = args.pg_log is not None and not gated
    out["gate"]["passed"] = all(out["gate"].values())
    print(json.dumps(out, indent=1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--probe", required=True)
    p = sub.add_parser("slow-send")
    p.add_argument("--ms", type=int, required=True)
    for name in ("load", "run"):
        p = sub.add_parser(name)
        p.add_argument("--ports", type=int, nargs="+", required=True)
    p.add_argument("--mode", choices=["users", "dash"], required=True)
    p.add_argument("--seconds", type=float, default=90)
    p.add_argument("--clients", type=int, default=8)
    p.add_argument("--seed", type=int)
    p.add_argument("--out", required=True)
    p = sub.add_parser("report")
    p.add_argument("--run", required=True)
    p.add_argument("--probe", nargs="+", required=True)
    p.add_argument("--pg-log", help="the Postgres log of the run's window (Postgres mode)")
    args = parser.parse_args()
    if args.cmd == "serve":
        serve(args)
    elif args.cmd == "slow-send":
        asyncio.run(_slow_send(args))
    elif args.cmd == "load":
        asyncio.run(_load(args))
    elif args.cmd == "run":
        asyncio.run(_run(args))
    else:
        report(args)


if __name__ == "__main__":
    main()
