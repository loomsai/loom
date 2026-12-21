"""scripts/ops/materialize_partitions.py over a fake ClickHouse: one mutation
per partition, in partition order, checked, retried once, and nothing issued
without --yes. A replica that lists the mutation or its parts late gets no
second mutation, and neither does a partition whose mutation still runs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import pytest

from scripts.ops import materialize_partitions as mp
from server.core.schema import build_check as bc
from tests.unit.clock_fake import ManualClock


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock()
    monkeypatch.setattr(mp.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(mp.time, "sleep", clock.sleep)
    return clock


def _plan(index: str, kept: int) -> str:
    skip = {"Type": "Skip", "Name": index, "Selected Parts": kept}
    read = {"Node Type": "ReadFromMergeTree", "Indexes": [{"Type": "PrimaryKey"}, skip]}
    return json.dumps([{"Plan": {"Node Type": "Expression", "Plans": [read]}}])


@dataclass
class Mutation:
    id: str
    command: str
    reads: str  # see FakeCH
    times_read: int = 0
    ran: bool = False


class FakeCH:
    """A table whose partitions each hold one part; `built` maps a partition to
    the names its part stores. `reads` spells what successive reads of
    system.mutations show of each mutation the script issues, its last letter
    repeating: '-' not listed (a replica that has not fetched it, or a killed
    one), 'r' running, 'd' done, 'f' failing. A mutation builds what it names
    when a read first lists it as done, unless the partition is in `deaf`
    (Cloud's build-nothing case); the first `stale` checks of the parts after
    that see the parts before it."""

    def __init__(
        self,
        built: dict[str, set[str]],
        deaf: set[str] | None = None,
        reads: str = "d",
        stale: int = 0,
    ) -> None:
        self.built, self.deaf, self.reads, self.stale = built, deaf or set(), reads, stale
        self.alters: list[str] = []
        self.mutations: list[Mutation] = []
        self.probes: list[str] = []
        self.old_parts: dict[str, set[str]] = {}
        self.old_checks = 0
        self.view = built

    class _Result:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self.result_rows = rows

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        if "version(), hostName()" in sql:
            return self._Result([("26.11", "h")])
        if "system.replicas" in sql:
            return self._Result([])
        if "default_kind = 'MATERIALIZED'" in sql:
            return self._Result([("content_excerpt_cased",)])
        if "system.data_skipping_indices" in sql:
            return self._Result([("content_excerpt_cased_text", "content_excerpt_cased")])
        if "FROM system.parts\n" in sql:
            # Every check of the parts starts with this read.
            self.view = self.old_parts if self.old_checks else self.built
            self.old_checks = max(0, self.old_checks - 1)
            return self._Result([(p, 1) for p in self.view])
        if "system.parts_columns" in sql:
            return self._Result(
                [
                    (p, c, 1)
                    for p, names in self.view.items()
                    for c in parameters["columns"]
                    if c in names
                ]
            )
        if sql.startswith("EXPLAIN"):
            p = parameters["partition"]
            self.probes.append(p)
            kept = 0 if "content_excerpt_cased_text" in self.view[p] else 1
            return self._Result([(_plan("content_excerpt_cased_text", kept),)])
        if "system.mutations" in sql:
            kind = re.search(r"match\(command, '([^']+)'\)", sql)
            rows = []
            for m in self.mutations:
                if "position(command" in sql and parameters["tag"] not in m.command:
                    continue
                if kind and not re.search(kind[1], m.command):
                    continue
                shown = m.reads[min(m.times_read, len(m.reads) - 1)]
                m.times_read += 1
                if shown == "d" and not m.ran:
                    m.ran = True
                    self._run(m.command)
                if shown != "-":
                    fail = "Code: 241. MEMORY_LIMIT_EXCEEDED" if shown == "f" else ""
                    rows.append((m.id, int(shown == "d"), fail))
            return self._Result(rows)
        raise AssertionError(sql)

    def command(self, sql: str) -> None:
        self.alters.append(sql)
        self.add(sql, self.reads)

    def add(self, command: str, reads: str) -> None:
        self.mutations.append(Mutation(f"m{len(self.mutations)}", command, reads))

    def _run(self, command: str) -> None:
        if "IN PARTITION ID '" not in command:
            return
        self.old_parts = {p: set(names) for p, names in self.built.items()}
        self.old_checks = self.stale
        partition = command.split("IN PARTITION ID '")[1].split("'")[0]
        if partition in self.built and partition not in self.deaf:
            for name in ("content_excerpt_cased_text", "content_excerpt_cased"):
                if f" {name} IN PARTITION" in command:
                    self.built[partition].add(name)


def _partitions(alters: list[str]) -> list[str]:
    return [a.split("IN PARTITION ID '")[1][:6] for a in alters]


ARGS = [
    "--table",
    "memory_embeddings",
    "--column",
    "content_excerpt_cased",
    "--index",
    "content_excerpt_cased_text",
]
BOTH = {"content_excerpt_cased", "content_excerpt_cased_text"}


def test_without_yes_nothing_is_issued():
    ch = FakeCH({"202401": set()})
    assert mp.main(ARGS, ch=ch) == 4
    assert ch.alters == []


def test_partitions_are_built_oldest_first_one_mutation_each():
    ch = FakeCH({"202403": set(), "202401": set(), "202402": {"content_excerpt_cased"}})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert _partitions(ch.alters) == ["202401", "202402", "202403"]
    assert ch.alters[0] == (
        "ALTER TABLE loom.memory_embeddings "
        "MATERIALIZE COLUMN content_excerpt_cased IN PARTITION ID '202401', "
        "MATERIALIZE INDEX content_excerpt_cased_text IN PARTITION ID '202401'"
    )
    # A partition that stores the column gets only the index.
    assert "COLUMN" not in ch.alters[1]
    assert all(names == BOTH for names in ch.built.values())
    # The plan probes every partition; each build re-probes only its own.
    assert ch.probes == ["202403", "202401", "202402", "202401", "202402", "202403"]


def test_a_finished_partition_is_skipped_on_a_rerun():
    ch = FakeCH({"202401": set(BOTH), "202402": set()})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert len(ch.alters) == 1 and "202402" in ch.alters[0]
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert len(ch.alters) == 1


def test_a_build_that_writes_nothing_is_issued_once_more_then_fails():
    ch = FakeCH({"202401": set()}, deaf={"202401"})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 7
    assert len(ch.alters) == 2


def test_a_mutation_that_reports_a_failure_stops_the_run(capsys):
    ch = FakeCH({"202401": set(), "202402": set()}, reads="rf")
    assert mp.main([*ARGS, "--yes"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert "mutation m0 reports: Code: 241" in capsys.readouterr().out
    # A rerun stops on it as well, issuing nothing.
    assert mp.main([*ARGS, "--yes"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert "find the table's unfinished mutations with a fail reason" in capsys.readouterr().out


# A replica of a replicated table can list a mutation late, drop it from a
# later read, or serve the parts from before it; none of that is a reason for
# a second mutation.
@pytest.mark.parametrize(
    ("reads", "stale"),
    [
        ("--d", 0),  # listed on the third read after the ALTER
        ("r-d", 0),  # listed running, missing from the next read, then done
        ("d", 1),  # done, and the next check of the parts sees the old ones
    ],
)
def test_a_replica_that_lags_gets_one_mutation_per_partition(reads, stale):
    ch = FakeCH({"202401": set(), "202402": set()}, reads=reads, stale=stale)
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert _partitions(ch.alters) == ["202401", "202402"]
    assert all(names == BOTH for names in ch.built.values())


def test_a_mutation_the_run_did_not_issue_is_not_taken_for_its_own(capsys):
    # The run's own mutation is listed from the third read after its ALTER. An
    # erasure's DELETE and another partition's build are listed from the read
    # after the ALTER on, an earlier build of the partition all along, and a
    # retention recalculation of the partition runs when the run reaches it.
    ch = FakeCH({"202401": set(), "202402": set()}, reads="--d")
    ch.add("DELETE WHERE org = 'o'", reads="-d")
    ch.add("MATERIALIZE INDEX content_excerpt_cased_text IN PARTITION ID '202312'", reads="-d")
    ch.add("MATERIALIZE INDEX other_text IN PARTITION ID '202401'", reads="d")
    ch.add("MATERIALIZE TTL IN PARTITION ID '202401'", reads="rd")
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert _partitions(ch.alters) == ["202401", "202402"]
    assert all(names == BOTH for names in ch.built.values())
    # Waiting for the recalculation as if it were a build would put the
    # partition's own build on a second attempt.
    assert "(attempt 2)" not in capsys.readouterr().out


def test_a_rerun_waits_for_the_mutation_a_stopped_run_left_running():
    ch = FakeCH({"202401": set(), "202402": set()})
    ch.add(
        "ALTER TABLE loom.memory_embeddings "
        "MATERIALIZE COLUMN content_excerpt_cased IN PARTITION ID '202401', "
        "MATERIALIZE INDEX content_excerpt_cased_text IN PARTITION ID '202401'",
        reads="rrd",
    )
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert _partitions(ch.alters) == ["202402"]
    assert all(names == BOTH for names in ch.built.values())


def test_a_mutation_never_listed_stops_the_run(clock):
    ch = FakeCH({"202401": set(), "202402": set()}, reads="-")
    assert mp.main([*ARGS, "--yes", "--settle-s", "30"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert clock.t == 30


def test_a_mutation_no_longer_listed_stops_the_run(clock):
    # Listed running until the read at 5 s, then gone, as after a KILL MUTATION.
    ch = FakeCH({"202401": set(), "202402": set()}, reads="rrr-")
    assert mp.main([*ARGS, "--yes", "--settle-s", "30"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert clock.t == 35


def test_an_unknown_column_is_refused():
    ch = FakeCH({"202401": set()})
    assert mp.main(["--table", "memory_embeddings", "--column", "no_such_column"], ch=ch) == 3
    assert ch.alters == []


def test_the_probe_counts_the_parts_an_index_kept():
    assert bc.parts_lacking_index(_plan("i", 3), "i") == 3
    assert bc.parts_lacking_index(_plan("i", 0), "i") == 0
    # A plan that never consulted the index counts what it reads.
    unconsulted = json.dumps([{"Plan": {"Indexes": [{"Type": "Partition", "Selected Parts": 2}]}}])
    assert bc.parts_lacking_index(unconsulted, "i") == 2
    assert bc.parts_lacking_index(json.dumps([{"Plan": {"Node Type": "ReadNothing"}}]), "i") == 0
