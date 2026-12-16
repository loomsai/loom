"""Build MATERIALIZED columns and text indexes into a table's existing parts,
one partition at a time.

A migration that adds a MATERIALIZED column or a skip index changes only the
metadata: inserts and merges write it into every new part, and the parts
already there go without it until something rewrites them. An old month's
parts rarely merge again, so this tool rewrites them, out of band, never at
boot:

    python -P -m scripts.ops.materialize_partitions --table conversations --index content_text

It reads `LOOM_CH_*` like `loom migrate` and prints the ClickHouse it talks
to before anything else. Without `--yes` it prints, per partition, what is
missing and stops. With `--yes`, for each partition that misses something,
in partition order (the oldest month first for a monthly key):

1. One mutation, `MATERIALIZE COLUMN ... IN PARTITION ID` and `MATERIALIZE
   INDEX ... IN PARTITION ID` for what that partition misses, so a mutation
   issued meanwhile (an erasure purge) waits on one partition's build at most.
2. Wait for it in system.mutations; a mutation that reports a failure stops
   the run.
3. Check every active part of the partition now stores each column
   (system.parts_columns) and each index (a lookup of a token no row holds
   keeps no part that has the index, `server.core.schema.build_check`).
   A build issued right after its `ADD INDEX` can write nothing on ClickHouse
   Cloud, so a partition still missing something gets the mutation once more,
   then fails the run.

A rerun skips the finished partitions, so the run can be stopped between
partitions (Ctrl-C) and started again. Only text indexes are checked.

Exit codes: 0 done or nothing to do, 3 refused, 4 needs `--yes`,
7 a partition still misses something, 8 a mutation failed.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path
from typing import Any

if (_ROOT := str(Path(__file__).resolve().parents[2])) not in sys.path:  # run as a file
    sys.path.insert(0, _ROOT)

from server.core.schema import build_check as bc
from server.core.schema.table_rebuild import (
    CONSISTENT,
    OK,
    POSTCONDITION,
    REFUSED,
    UNCONFIRMED,
    log,
    print_target,
)

MUTATION_FAILED = 8
_PARTITION_ID = re.compile(r"^[A-Za-z0-9_-]+$")


class Refused(Exception):
    """The table, a column or an index is not what the run needs."""


class Build:
    def __init__(self, ch: Any, args: argparse.Namespace) -> None:
        self.ch, self.args = ch, args
        self.table = args.table
        self.columns: list[str] = args.column or []
        self.indexes: dict[str, str] = {}
        materialized = {
            name
            for (name,) in self.q(
                "SELECT name FROM system.columns WHERE database = currentDatabase() "
                "AND table = {table:String} AND default_kind = 'MATERIALIZED'",
                table=self.table,
            )
        }
        for c in self.columns:
            if c not in materialized:
                raise Refused(f"loom.{self.table} has no MATERIALIZED column {c}")
        text = dict(self.q(bc.TEXT_INDEXES_SQL, table=self.table))
        for i in args.index or []:
            if i not in text:
                raise Refused(f"loom.{self.table} has no text index {i}")
            self.indexes[i] = str(text[i])
        if not self.columns and not self.indexes:
            raise Refused("name at least one --column or --index")

    def q(self, sql: str, **params: Any) -> list[Any]:
        return list(self.ch.query(sql, parameters=params, settings=CONSISTENT).result_rows)

    def missing(self, only: str | None = None) -> dict[str, list[str]]:
        """partition -> the columns and indexes some of its active parts lack,
        in every partition, or in `only` when it is given."""
        parts = {str(p): int(n) for p, n in self.q(bc.PARTS_SQL, table=self.table)}
        if only is not None:
            parts = {p: n for p, n in parts.items() if p == only}
        rows = self.q(bc.COLUMN_PARTS_SQL, table=self.table, columns=self.columns)
        out = bc.columns_missing(
            parts, [(str(p), str(c), int(n)) for p, c, n in rows], self.columns
        )
        for partition in parts:
            for name, expr in self.indexes.items():
                sql = bc.index_probe_sql(f"loom.{self.table}", expr, in_partition=True)
                plan = "\n".join(str(r[0]) for r in self.q(sql, partition=partition))
                if bc.parts_lacking_index(plan, name):
                    out.setdefault(partition, []).append(name)
        return out

    def materialize(self, partition: str, names: list[str]) -> str:
        """Issue one mutation building `names` in `partition` and wait for it;
        the failure reason, or ''."""
        if not _PARTITION_ID.match(partition):
            raise Refused(f"unexpected partition id {partition!r}")
        clauses = [
            f"MATERIALIZE {'COLUMN' if n in self.columns else 'INDEX'} {n} "
            f"IN PARTITION ID '{partition}'"
            for n in names
        ]
        before = set(self.mutation_ids())
        self.ch.command(f"ALTER TABLE loom.{self.table} {', '.join(clauses)}")
        ours = [m for m in self.mutation_ids() if m not in before]
        while True:
            pending = self.q(
                "SELECT mutation_id, latest_fail_reason FROM system.mutations "
                "WHERE database = currentDatabase() AND table = {table:String} "
                "AND mutation_id IN {ids:Array(String)} AND NOT is_done",
                table=self.table,
                ids=ours,
            )
            if not pending:
                return ""
            failed = [str(why) for _, why in pending if why]
            if failed:
                return failed[0]
            time.sleep(self.args.poll_s)

    def mutation_ids(self) -> list[str]:
        return [
            str(m)
            for (m,) in self.q(
                "SELECT mutation_id FROM system.mutations "
                "WHERE database = currentDatabase() AND table = {table:String}",
                table=self.table,
            )
        ]

    def run(self) -> int:
        todo = self.missing()
        if not todo:
            log(f"every active part of loom.{self.table} has what was named: nothing to do")
            return OK
        for partition in sorted(todo):
            log(f"  partition {partition}: missing {', '.join(todo[partition])}")
        if not self.args.yes:
            log(f"{len(todo)} partitions to build; rerun with --yes to build them")
            return UNCONFIRMED
        for partition in sorted(todo):
            names = todo[partition]
            for attempt in (1, 2):
                log(f"partition {partition}: building {', '.join(names)} (attempt {attempt})")
                started = time.monotonic()
                why = self.materialize(partition, names)
                if why:
                    log(f"FAILED: the mutation on partition {partition} reports: {why}")
                    return MUTATION_FAILED
                names = self.missing(partition).get(partition, [])
                if not names:
                    log(f"partition {partition}: done in {time.monotonic() - started:.0f} s")
                    break
            if names:
                log(f"FAILED: partition {partition} still misses {', '.join(names)}")
                return POSTCONDITION
        log(f"loom.{self.table}: {len(todo)} partitions built")
        return OK


def parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--table", required=True, help="table name without the database")
    ap.add_argument("--column", action="append", help="a MATERIALIZED column to build")
    ap.add_argument("--index", action="append", help="a text index to build")
    ap.add_argument("--yes", action="store_true", help="build what the plan prints")
    ap.add_argument("--poll-s", type=float, default=5.0, help="how often to check a mutation")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None, ch: Any = None) -> int:
    args = parse(argv)
    if ch is None:
        from server.core.schema.migrate import client

        ch = client()
    print_target(ch, args.table)
    try:
        return Build(ch, args).run()
    except Refused as e:
        log("REFUSED:", e)
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
