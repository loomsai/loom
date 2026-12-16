"""scripts/ops/materialize_partitions.py over a fake ClickHouse: one mutation
per partition, in partition order, checked, retried once, and nothing issued
without --yes."""

from __future__ import annotations

import json
from typing import Any

from scripts.ops import materialize_partitions as mp
from server.core.schema import build_check as bc


def _plan(index: str, kept: int) -> str:
    skip = {"Type": "Skip", "Name": index, "Selected Parts": kept}
    read = {"Node Type": "ReadFromMergeTree", "Indexes": [{"Type": "PrimaryKey"}, skip]}
    return json.dumps([{"Plan": {"Node Type": "Expression", "Plans": [read]}}])


class FakeCH:
    """A table whose partitions each hold one part; `built` maps a partition to
    the names its part stores. A mutation builds what it names, unless the
    partition is in `deaf` (Cloud's build-nothing case)."""

    def __init__(self, built: dict[str, set[str]], deaf: set[str] | None = None) -> None:
        self.built, self.deaf = built, deaf or set()
        self.alters: list[str] = []
        self.mutations: list[str] = []
        self.probes: list[str] = []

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
            return self._Result([(p, 1) for p in self.built])
        if "system.parts_columns" in sql:
            return self._Result(
                [
                    (p, c, 1)
                    for p, names in self.built.items()
                    for c in parameters["columns"]
                    if c in names
                ]
            )
        if sql.startswith("EXPLAIN"):
            p = parameters["partition"]
            self.probes.append(p)
            kept = 0 if "content_excerpt_cased_text" in self.built[p] else 1
            return self._Result([(_plan("content_excerpt_cased_text", kept),)])
        if "NOT is_done" in sql:
            return self._Result([])
        if "system.mutations" in sql:
            return self._Result([(m,) for m in self.mutations])
        raise AssertionError(sql)

    def command(self, sql: str) -> None:
        self.alters.append(sql)
        self.mutations.append(f"m{len(self.mutations)}")
        partition = sql.split("IN PARTITION ID '")[1].split("'")[0]
        if partition not in self.deaf:
            for name in ("content_excerpt_cased_text", "content_excerpt_cased"):
                if f" {name} IN PARTITION" in sql:
                    self.built[partition].add(name)


ARGS = [
    "--table",
    "memory_embeddings",
    "--column",
    "content_excerpt_cased",
    "--index",
    "content_excerpt_cased_text",
    "--poll-s",
    "0",
]
BOTH = {"content_excerpt_cased", "content_excerpt_cased_text"}


def test_without_yes_nothing_is_issued():
    ch = FakeCH({"202401": set()})
    assert mp.main(ARGS, ch=ch) == 4
    assert ch.alters == []


def test_partitions_are_built_oldest_first_one_mutation_each():
    ch = FakeCH({"202403": set(), "202401": set(), "202402": {"content_excerpt_cased"}})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert [a.split("IN PARTITION ID '")[1][:6] for a in ch.alters] == [
        "202401",
        "202402",
        "202403",
    ]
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
