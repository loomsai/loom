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
2. Wait for it in system.mutations, which lists it as a MATERIALIZE COLUMN or
   INDEX that names the partition. A mutation that reports a failure stops the
   run, and every rerun while it fails. The reason it reports can come from
   another mutation of the same parts that ClickHouse applies with it, queued
   before or after it (a retention MATERIALIZE TTL, an erasure DELETE): find
   the table's unfinished mutations with a fail reason and fix the cause, or
   KILL MUTATION the one it comes from. A killed erasure mutation needs its
   saga resumed (docs/features/memory/retention-and-erasure.md).
   On a replicated table the replica that answers a read may not list the
   mutation yet: the run waits up to `--settle-s` for it to be listed, then
   stops, and also stops when it goes unlisted that long (a KILL MUTATION).
3. Check every active part of the partition now stores each column
   (system.parts_columns) and each index (a lookup of a token no row holds
   keeps no part that has the index, `server.core.schema.build_check`),
   checking again for up to `--settle-s`, since a replica can serve the old
   parts for a few seconds after the mutation is done. A build issued right
   after its `ADD INDEX` can write nothing on ClickHouse Cloud, so a
   partition still missing something gets the mutation once more, then fails
   the run.

A rerun skips the finished partitions and waits for a partition's mutation
that a stopped run left running instead of issuing another, so the run can
be stopped (Ctrl-C) and started again. Only text indexes are checked.

Exit codes: 0 done or nothing to do, 3 refused, 4 needs `--yes`,
7 a partition still misses something, 8 a mutation failed or was not listed.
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
        """Issue one mutation building `names` in `partition` and wait for it,
        or wait for the partition's mutation a stopped run left running; the
        failure reason, or ''."""
        if not _PARTITION_ID.match(partition):
            raise Refused(f"unexpected partition id {partition!r}")
        listed = self.mutations(partition)
        running = sorted(m for m, (done, _) in listed.items() if not done)
        if running:
            log(f"partition {partition}: waiting for its running mutation {', '.join(running)}")
            return self.wait(partition, set(running))
        clauses = [
            f"MATERIALIZE {'COLUMN' if n in self.columns else 'INDEX'} {n} "
            f"IN PARTITION ID '{partition}'"
            for n in names
        ]
        self.ch.command(f"ALTER TABLE loom.{self.table} {', '.join(clauses)}")
        # A replica of a replicated table lists a new mutation when it has
        # fetched it, so the first reads may not show it yet.
        deadline = time.monotonic() + self.args.settle_s
        while not (ours := self.mutations(partition).keys() - listed.keys()):
            if time.monotonic() >= deadline:
                return (
                    f"no new mutation is listed after {self.args.settle_s:g} s; "
                    "a rerun waits for it once system.mutations lists it"
                )
            time.sleep(self.args.poll_s)
        return self.wait(partition, ours)

    def wait(self, partition: str, ours: set[str]) -> str:
        """Wait until every mutation in `ours` is listed as done; the failure
        reason, or ''. The replica that answers may not list one yet, which
        counts as not done for up to --settle-s since all were last listed."""
        listed_at = time.monotonic()
        while True:
            listed = self.mutations(partition)
            for m in sorted(ours & listed.keys()):
                done, why = listed[m]
                if why and not done:
                    return (
                        f"mutation {m} reports: {why}; a rerun stops on it while it fails. "
                        "The reason can come from another mutation of the same parts that "
                        "ClickHouse applies with it: find the table's unfinished mutations "
                        "with a fail reason in system.mutations and fix the cause, or KILL "
                        "MUTATION the one it comes from. A killed erasure mutation needs its "
                        "saga resumed (docs/features/memory/retention-and-erasure.md)"
                    )
            if ours <= listed.keys():
                if all(listed[m][0] for m in ours):
                    return ""
                listed_at = time.monotonic()
            elif time.monotonic() - listed_at >= self.args.settle_s:
                return f"mutation {', '.join(sorted(ours))} is no longer listed (killed?)"
            time.sleep(self.args.poll_s)

    def still_missing(self, partition: str) -> list[str]:
        """What `partition` still misses, checked again every --poll-s for up
        to --settle-s while it misses something: a replica can serve the old
        parts for a few seconds after the mutation is done."""
        deadline = time.monotonic() + self.args.settle_s
        while True:
            names = self.missing(partition).get(partition, [])
            if not names or time.monotonic() >= deadline:
                return names
            time.sleep(self.args.poll_s)

    def mutations(self, partition: str) -> dict[str, tuple[bool, str]]:
        """id -> (done, latest failure) of the builds of the partition, as the
        replica that answers lists them: a MATERIALIZE COLUMN or INDEX whose
        command names the partition. That leaves out other partitions' builds,
        an erasure's DELETE and a retention recalculation's MATERIALIZE TTL."""
        rows = self.q(
            "SELECT mutation_id, is_done, latest_fail_reason FROM system.mutations "
            "WHERE database = currentDatabase() AND table = {table:String} "
            "AND position(command, {tag:String}) > 0 "
            "AND match(command, 'MATERIALIZE (COLUMN|INDEX) ')",
            table=self.table,
            tag=f"IN PARTITION ID '{partition}'",
        )
        return {str(m): (bool(done), str(why)) for m, done, why in rows}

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
                    log(f"FAILED: partition {partition}: {why}")
                    return MUTATION_FAILED
                names = self.still_missing(partition)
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
    ap.add_argument(
        "--poll-s",
        type=float,
        default=5.0,
        help="how often to check a mutation and the partition's parts",
    )
    ap.add_argument(
        "--settle-s",
        type=float,
        default=60.0,
        help="how long to wait for a replica to list the mutation and serve its parts",
    )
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
