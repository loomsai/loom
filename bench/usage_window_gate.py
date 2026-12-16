"""Whether a usage-events retention of N days leaves the fact leg's top 10 unchanged.

`retention_memory_usage_events_days` makes every reader of `loom.memory_usage_events`
count only credits of the last N - 1 days. The usage fold's `used_cited` credit and its
clock then come from that window, and the fact leg ranks on the fold. This gate replays
one namespace's usage under each candidate N and under N = 0, and compares the top 10 of
seeded candidate pools. Free: no provider, no embedder, no server.

`export` writes one namespace's rows to a directory (three JSONEachRow files) from the
ClickHouse the server settings name (`LOOM_CH_*`); with no `--org`/`--namespace` it takes
the namespace with the most credits (positive non-recall events). `run` loads a directory
into clickhouse-local under `schemas/schema.sql`'s definitions and, for each candidate:

- folds each memory as production does after its last event in the dump (its last
  refold): `usage_fold.IDENTITY_STATEMENT` itself, with the window bound at the end of
  that event's UTC day, the memories that share the day in one statement, then
  `usage_fold._targets` over the totals. A window bound up to a day late leaves out
  more credits, never fewer;
- scores `--queries` pools of `--pool` memories, drawn from those with a folded row at
  N = 0, with seeded uniform base scores, through `reinforcement.apply_folded_reinforcement`
  (the deployment's weight and half-life, `use_scale` 0, now = the dump's newest event),
  and compares each pool's top-10 set with N = 0's;
- replays each rejection at its own time against `--demote-threshold` (default the
  setting; 0 reports that the quarantine was not exercised).

Non-vacuity: a candidate gets a verdict only if the dump spans more than N - 1 days, at
least `--min-credits` positive non-recall events over `--min-memories` memories fall
outside the window, and `--min-pools` pools hold a memory whose fold differs from
N = 0's. It passes with identical top-10 sets on at least 99% of the pools and no
quarantine decision changed.

    PYTHONPATH=$PWD .venv/bin/python bench/usage_window_gate.py export --out /tmp/usage-dump
    PYTHONPATH=$PWD .venv/bin/python bench/usage_window_gate.py run /tmp/usage-dump
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from clickhouse_connect.driver.binding import bind_query

from server.memory.app.reinforcement import apply_folded_reinforcement
from server.memory.workers import usage_fold
from server.settings import settings

ROOT = Path(__file__).resolve().parents[1]
CANDIDATES = (31, 90, 180, 365)
TABLES = ("memory_usage_events", "memory_usage_totals", "memory")
PASS_SHARE = 0.99
TOP = 10

# The columns each file holds: what the fold and the replay read, nothing else (no
# principal, no run id, no content).
EXPORT_SQL = {
    "memory_usage_events": """
        SELECT toString(memory_id) AS memory_id, org, namespace, event_type, event_count,
               ts, credited_at
        FROM loom.memory_usage_events
        WHERE org = {org:String} AND namespace = {ns:String}
    """,
    "memory_usage_totals": """
        SELECT org, namespace, toString(memory_id) AS memory_id, recall_count,
               evidence_count, used_count, harm_count, last_recalled_at, bumped_at
        FROM loom.memory_usage_totals
        WHERE org = {org:String} AND namespace = {ns:String}
    """,
    "memory": """
        SELECT org, namespace, agent, user_id, session_id, memory_key,
               toString(memory_id) AS memory_id, version, reinforcement_count,
               last_reinforced_at, created_at
        FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
    """,
}

BUSIEST_SQL = """
    SELECT org, namespace, countIf(event_type != 'recall' AND event_count > 0) AS n
    FROM loom.memory_usage_events
    GROUP BY org, namespace ORDER BY n DESC LIMIT 1
"""


# ---- clickhouse-local ----


def _clickhouse() -> str:
    found = shutil.which("clickhouse")
    if found is None:
        raise SystemExit("the clickhouse binary is needed (clickhouse local)")
    return found


def _ddl(table: str) -> str:
    schema = (ROOT / "schemas" / "schema.sql").read_text()
    body = schema.split(f"CREATE TABLE IF NOT EXISTS loom.{table}\n", 1)[1]
    return f"CREATE TABLE loom.{table}\n" + body.split(";", 1)[0]


def _quote(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


class Local:
    """A clickhouse-local database kept under a directory."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.binary = _clickhouse()

    def script(self, statements: list[str]) -> list[dict[str, Any]]:
        """Run `statements` in one session; the JSONEachRow rows every read printed."""
        out = subprocess.run(
            [
                self.binary,
                "local",
                "--multiquery",
                "--session_timezone=UTC",
                "--path",
                str(self.path),
            ],
            input=";\n".join(statements),
            capture_output=True,
            text=True,
        )
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip()[-2000:])
        return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]

    def load(self, dump: Path) -> None:
        statements = ["CREATE DATABASE IF NOT EXISTS loom"]
        for table in TABLES:
            statements.append(_ddl(table))
            statements.append(
                f"INSERT INTO loom.{table} FROM INFILE {_quote(str(dump / f'{table}.jsonl'))} "
                "SETTINGS input_format_skip_unknown_fields = 1 FORMAT JSONEachRow"
            )
        self.script(statements)

    def read(self, sql: str) -> list[dict[str, Any]]:
        return self.script([f"{sql} FORMAT JSONEachRow"])

    def bound(self, sql: str, batches: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """`sql` once per parameter set, in one session, every row of every run."""
        statements = []
        for params in batches:
            _, values = bind_query(sql, params, UTC)
            statements += [f"SET {name} = {_quote(str(v))}" for name, v in values.items()]
            statements.append(f"{sql} FORMAT JSONEachRow")
        return self.script(statements) if statements else []


def _time(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return datetime.fromisoformat(str(value)).replace(tzinfo=None)


@contextmanager
def _retention(days: int) -> Iterator[None]:
    before = settings.retention_memory_usage_events_days
    settings.retention_memory_usage_events_days = days
    try:
        yield
    finally:
        settings.retention_memory_usage_events_days = before


# ---- the replay ----


@dataclass
class Dump:
    events: list[dict[str, Any]]
    totals: list[dict[str, Any]]
    memories: list[dict[str, Any]]
    refold_at: dict[tuple[str, str, str], datetime]
    newest: datetime
    span_days: float


def read_dump(local: Local) -> Dump:
    events = local.read(
        "SELECT org, namespace, toString(memory_id) AS mid, event_type, event_count, ts, "
        "credited_at FROM loom.memory_usage_events ORDER BY ts"
    )
    for e in events:
        e["ts"], e["credited_at"] = _time(e["ts"]), _time(e["credited_at"])
    totals = local.read(
        "SELECT org, namespace, toString(memory_id) AS mid, sum(recall_count) AS recall_total, "
        "sum(evidence_count) AS evidence_total, sum(used_count) AS used_total, "
        "sum(harm_count) AS harm_total, max(last_recalled_at) AS last_recalled "
        "FROM loom.memory_usage_totals GROUP BY org, namespace, memory_id"
    )
    for t in totals:
        t["last_recalled"] = _time(t["last_recalled"])
    memories = local.read(
        "SELECT org, namespace, agent, user_id, memory_key, toString(memory_id) AS mid, "
        "reinforcement_count, last_reinforced_at, created_at FROM loom.memory FINAL"
    )
    last: dict[tuple[str, str, str], datetime] = {}
    for e in events:
        key = (str(e["org"]), str(e["namespace"]), str(e["mid"]))
        last[key] = max(last.get(key, e["ts"]), e["ts"])
    # One fold statement per day, not one per memory.
    refold_at = {
        k: t.replace(hour=23, minute=59, second=59, microsecond=0) for k, t in last.items()
    }
    times = [e["ts"] for e in events]
    newest = max(times, default=datetime(1970, 1, 1))
    span = (newest - min(times)).total_seconds() / 86400 if times else 0.0
    return Dump(events, totals, memories, refold_at, newest, span)


Folded = dict[tuple[str, str, str], tuple[int, datetime]]


def fold(
    local: Local, dump: Dump, days: int, holders: dict[tuple[str, str, str], str] | None = None
) -> tuple[Folded, dict[tuple[str, str, str], str]]:
    """Each identity's folded (reinforcement, clock) under a retention of `days`, keyed by
    (agent, user_id, memory_key), and the memory that folded it last; an identity with no
    reinforcing activity is absent. A memory's write-time base replaces only a row it
    folded itself (`usage_fold._keep_own_resets`): `holders`, the N = 0 replay's end state,
    stands in for the rows before the replay. The dump holds only each memory's last
    refold, so for an identity with several memories this is an approximation: a reset
    whose memory took the row at an earlier refold the dump lacks reads as dropped."""
    by_time: dict[datetime, list[tuple[str, str, str]]] = defaultdict(list)
    for t in dump.totals:
        key = (str(t["org"]), str(t["namespace"]), str(t["mid"]))
        if key in dump.refold_at:
            by_time[dump.refold_at[key]].append(key)
    with _retention(days):
        batches = [
            usage_fold._scope_params(keys, now=at)
            for at, keys in sorted(by_time.items())
            for keys in _chunks(keys, 1000)
        ]
        rows = local.bound(usage_fold.IDENTITY_STATEMENT, batches)
        by_id: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            r["last_credited"] = _time(r["last_credited"])
            r["written_at"] = _time(r["written_at"])
            by_id[(str(r["org"]), str(r["namespace"]), str(r["mid"]))].append(r)
        targets = usage_fold._targets(dump.totals, by_id)
    folded: Folded = {}
    held = dict(holders or {})
    # The last refold's row is the identity's newest, as in the ReplacingMergeTree.
    for target in sorted(targets, key=lambda x: dump.refold_at[(x.org, x.namespace, x.memory_id)]):
        ident = (target.agent, target.user_id, target.memory_key)
        if target.reinforcement is None or (target.resets and held.get(ident) != target.memory_id):
            continue
        folded[ident] = (int(target.reinforcement), target.last_activity)
        held[ident] = target.memory_id
    return folded, held


def _chunks(items: list[Any], size: int) -> Iterator[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _window_start(at: datetime, days: int) -> datetime:
    return datetime(1970, 1, 1) if days <= 0 else at - timedelta(days=days - 1)


@dataclass
class Verdict:
    days: int
    span_days: float
    credits_outside: int
    retractions_outside: int
    memories_outside: int
    pools: int
    pools_touched: int
    pools_same_top: int
    rejections: int
    quarantine_changes: int | None
    verdict: str
    reasons: list[str] = field(default_factory=list)


def outside(dump: Dump, days: int) -> tuple[int, int, int]:
    """Credits (positive non-recall events) and retractions whose credit time lies before
    the window as of their memory's refold, and the memories the credits touch."""
    credits = retractions = 0
    touched: set[tuple[str, str, str]] = set()
    for e in dump.events:
        key = (str(e["org"]), str(e["namespace"]), str(e["mid"]))
        if e["credited_at"] >= _window_start(dump.refold_at[key], days):
            continue
        if e["event_count"] < 0:
            retractions += 1
        elif e["event_type"] != "recall":
            credits += 1
            touched.add(key)
    return credits, retractions, len(touched)


def quarantine_changes(dump: Dump, days: int, threshold: int) -> int | None:
    """Rejections whose quarantine decision differs from N = 0's, replayed each at its
    own time; None when the threshold is 0 (the quarantine is off)."""
    if threshold <= 0:
        return None
    seen: dict[tuple[str, str, str], list[tuple[datetime, int]]] = defaultdict(list)
    changed = 0
    for e in dump.events:
        if e["event_type"] != "rejection":
            continue
        key = (str(e["org"]), str(e["namespace"]), str(e["mid"]))
        seen[key].append((e["credited_at"], int(e["event_count"])))
        start = _window_start(e["ts"], days)
        everything = sum(n for _at, n in seen[key])
        windowed = sum(n for at, n in seen[key] if at >= start)
        changed += (everything >= threshold) != (windowed >= threshold)
    return changed


def pools(
    dump: Dump, eligible: list[tuple[str, str, str]], queries: int, size: int, seed: int
) -> Iterator[list[tuple[tuple[str, str, str], float]]]:
    """Seeded pools of memory identities with uniform base scores."""
    rng = random.Random(seed)
    for _ in range(queries):
        members = rng.sample(eligible, min(size, len(eligible)))
        yield [(m, rng.random()) for m in members]


def top(
    pool: list[tuple[tuple[str, str, str], float]],
    folded: Folded,
    base: dict[tuple[str, str, str], dict[str, Any]],
    now: datetime,
) -> frozenset[tuple[str, str, str]]:
    rows: list[dict[str, Any]] = []
    for ident, score in pool:
        m = base[ident]
        rows.append(
            {
                "agent": ident[0],
                "user_id": ident[1],
                "memory_key": ident[2],
                "rank_score": score,
                "reinforcement_sql": 0.0,
                "reinforcement_base": int(m["reinforcement_count"] or 1),
                "last_reinforced_base": _time(m["last_reinforced_at"]),
                "created_at": _time(m["created_at"]),
                "ident": ident,
            }
        )
    apply_folded_reinforcement(
        rows,
        folded,
        weight=float(settings.memory_search_reinforcement_weight),
        half_life_days=float(settings.memory_search_reinforcement_half_life_days),
        use_scale=0.0,
        now=now.replace(tzinfo=UTC),
    )
    rows.sort(key=lambda r: -float(r["rank_score"]))
    return frozenset(r["ident"] for r in rows[:TOP])


def run(
    dump_dir: Path,
    *,
    candidates: tuple[int, ...] = CANDIDATES,
    queries: int = 500,
    pool: int = 50,
    seed: int = 0,
    threshold: int | None = None,
    min_credits: int = 1000,
    min_memories: int = 100,
    min_pools: int = 100,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="usage-window-gate-") as tmp:
        local = Local(Path(tmp))
        local.load(dump_dir)
        dump = read_dump(local)
        baseline, holders = fold(local, dump, 0)
        folds = {days: fold(local, dump, days, holders)[0] for days in candidates}
    demote = settings.memory_negative_demote_threshold if threshold is None else threshold
    base = {(str(m["agent"]), str(m["user_id"]), str(m["memory_key"])): m for m in dump.memories}
    eligible = sorted(k for k in baseline if k in base)
    drawn = list(pools(dump, eligible, queries, pool, seed))
    reference = [top(p, baseline, base, dump.newest) for p in drawn]
    rejections = sum(e["event_type"] == "rejection" for e in dump.events)
    verdicts = []
    for days in candidates:
        folded = folds[days]
        moved = {k for k in set(baseline) | set(folded) if baseline.get(k) != folded.get(k)}
        same = sum(
            top(p, folded, base, dump.newest) == ref
            for p, ref in zip(drawn, reference, strict=True)
        )
        credits, retractions, memories = outside(dump, days)
        touched = sum(any(ident in moved for ident, _ in p) for p in drawn)
        changes = quarantine_changes(dump, days, demote)
        reasons = []
        if dump.span_days <= days - 1:
            reasons.append(f"the dump spans {dump.span_days:.1f} days, not more than {days - 1}")
        if credits < min_credits or memories < min_memories:
            reasons.append(
                f"{credits} credits over {memories} memories outside the window, "
                f"below {min_credits} over {min_memories}"
            )
        if touched < min_pools:
            reasons.append(f"{touched} pools hold a memory the window moves, below {min_pools}")
        if reasons:
            verdict = "no verdict"
        elif same >= PASS_SHARE * len(drawn) and not changes:
            verdict = "pass"
        else:
            verdict = "fail"
        verdicts.append(
            Verdict(
                days=days,
                span_days=round(dump.span_days, 1),
                credits_outside=credits,
                retractions_outside=retractions,
                memories_outside=memories,
                pools=len(drawn),
                pools_touched=touched,
                pools_same_top=same,
                rejections=rejections,
                quarantine_changes=changes,
                verdict=verdict,
                reasons=reasons,
            )
        )
    return {
        "rows": {
            "memory_usage_events": len(dump.events),
            "memory_usage_totals": len(dump.totals),
            "memory": len(dump.memories),
        },
        "folded_at_zero": len(baseline),
        "demote_threshold": demote,
        "candidates": [asdict(v) for v in verdicts],
    }


# ---- export ----


async def export(out: Path, org: str | None, namespace: str | None) -> dict[str, Any]:
    from server.core.ch import CHClient

    ch = CHClient()
    await ch.connect()
    try:
        if not (org and namespace):
            row = await ch.query_one(BUSIEST_SQL)
            if not row:
                raise SystemExit("no usage events to export")
            org, namespace = str(row["org"]), str(row["namespace"])
        out.mkdir(parents=True, exist_ok=True)
        counts = {}
        for table, sql in EXPORT_SQL.items():
            rows = await ch.query_all(sql, {"org": org, "ns": namespace})
            with (out / f"{table}.jsonl").open("w") as f:
                for r in rows:
                    f.write(json.dumps(r, default=str) + "\n")
            counts[table] = len(rows)
        return counts
    finally:
        await ch.disconnect()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export", help="dump one namespace's usage rows")
    exp.add_argument("--out", type=Path, required=True)
    exp.add_argument("--org")
    exp.add_argument("--namespace")
    gate = sub.add_parser("run", help="replay a dump under each candidate retention")
    gate.add_argument("dump", type=Path)
    gate.add_argument("--candidates", default=",".join(map(str, CANDIDATES)))
    gate.add_argument("--queries", type=int, default=500)
    gate.add_argument("--pool", type=int, default=50)
    gate.add_argument("--seed", type=int, default=0)
    gate.add_argument("--demote-threshold", type=int)
    gate.add_argument("--min-credits", type=int, default=1000)
    gate.add_argument("--min-memories", type=int, default=100)
    gate.add_argument("--min-pools", type=int, default=100)
    args = parser.parse_args(argv)
    if args.command == "export":
        print(json.dumps(asyncio.run(export(args.out, args.org, args.namespace)), indent=2))
        return 0
    report = run(
        args.dump,
        candidates=tuple(int(c) for c in args.candidates.split(",")),
        queries=args.queries,
        pool=args.pool,
        seed=args.seed,
        threshold=args.demote_threshold,
        min_credits=args.min_credits,
        min_memories=args.min_memories,
        min_pools=args.min_pools,
    )
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
