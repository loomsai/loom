"""`derived_sources`, the lineage a `derived` row's standing is read from, run on
clickhouse-local against the real `loom.memory_belief_sources` and
`loom.memory_versions`: the rows it was derived from are its `derived_from` links, and
each comes with every class its versions held."""

from __future__ import annotations

import pytest

from server.memory.app import standing as row_standing
from server.memory.domain import standing
from server.memory.store import reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


SUMMARY, ASSERTED, EXTERNAL, CITED, OTHER, GONE = (_id(n) for n in range(1, 7))


def _version(memory_id: str, key: str, source_class: str, version: int, ns: str = "ns") -> str:
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, memory_key, memory_id,"
        " memory_type, value, version, source_class) VALUES"
        f" ('o', '{ns}', 'a', '{key}', '{memory_id}', 'semantic', 'v', {version},"
        f" '{source_class}')"
    )


def _link(
    key: str, memory_id: str, evidence_id: str, support_type: str = "derived_from", ns: str = "ns"
) -> str:
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        f" evidence_id, support_type) VALUES ('o', '{ns}', '{key}', '{memory_id}',"
        f" '{evidence_id}', '{support_type}')"
    )


def _local_ch(*rows: str) -> LocalCH:
    return LocalCH(ddl("memory_belief_sources"), ddl("memory_versions"), *rows)


def _classes(sources: list[dict[str, str]]) -> set[tuple[str, str]]:
    return {(s["memory_id"], s["source_class"]) for s in sources}


async def test_a_summary_reads_its_own_earlier_class_and_its_derived_from_rows() -> None:
    ch = _local_ch(
        # The summary was written over the head of a merged row that came from a tool.
        _version(SUMMARY, "k_sum", "external", 1),
        _version(SUMMARY, "k_sum", "derived", 2),
        _version(ASSERTED, "k_a", "asserted", 1),
        _version(EXTERNAL, "k_e", "external", 1),
        _version(CITED, "k_c", "imported", 1),
        _link("k_sum", SUMMARY, ASSERTED),
        _link("k_sum", SUMMARY, EXTERNAL),
        # Evidence the summary cites is not what it was derived from.
        _link("k_sum", SUMMARY, CITED, "source"),
        # Another row's lineage, and another namespace's rows under the same key and ids.
        _link("k_other", OTHER, CITED),
        _link("k_sum", SUMMARY, CITED, ns="elsewhere"),
        _version(CITED, "k_c", "imported", 1, ns="elsewhere"),
    )
    got = await reads.derived_sources("o", "ns", SUMMARY, "k_sum", limit=65, ch=ch)
    assert _classes(got) == {
        (SUMMARY, "derived"),
        (SUMMARY, "external"),
        (ASSERTED, "asserted"),
        (EXTERNAL, "external"),
    }
    assert {s["memory_id"]: s["memory_key"] for s in got}[ASSERTED] == "k_a"


async def test_a_linked_row_the_history_does_not_hold_comes_with_no_class() -> None:
    ch = _local_ch(_version(ASSERTED, "k_a", "asserted", 1), _link("k_sum", SUMMARY, GONE))
    got = await reads.derived_sources("o", "ns", SUMMARY, "k_sum", limit=65, ch=ch)
    # The summary's own version is not in the history yet: no class is made up for it.
    assert _classes(got) == {(GONE, "")}


async def test_a_derived_row_the_history_does_not_show_yet_stands_as_derived() -> None:
    # Just written at a key that holds an older derived row: a replica that lags, or a
    # commit not published yet, shows the older row's history and none of its own.
    new = {"memory_id": SUMMARY, "memory_key": "k_sum", "source_class": "derived"}
    ch = _local_ch(_version(OTHER, "k_sum", "derived", 1))
    assert await reads.derived_sources("o", "ns", SUMMARY, "k_sum", limit=65, ch=ch) == []
    got = await row_standing.as_successor(new, org="o", namespace="ns", ch=ch)
    assert got == standing.class_standing("derived")
    assert not standing.outranks(standing.of_row({"source_class": "derived"}), got)
    # Rewritten as `derived` over a tool result: the class it held before still counts.
    over = _local_ch(_version(SUMMARY, "k_sum", "external", 1))
    got = await row_standing.as_successor(new, org="o", namespace="ns", ch=over)
    assert got == standing.class_standing("external")


async def test_the_lineage_is_read_your_writes() -> None:
    class Recording(LocalCH):
        seen: list[str] = []

        async def query_all(self, sql: str, params=None, **kw):
            self.seen.append(sql)
            return await super().query_all(sql, params, **kw)

    ch = Recording(ddl("memory_belief_sources"), ddl("memory_versions"))
    await reads.derived_sources("o", "ns", SUMMARY, "k_sum", limit=65, ch=ch)
    assert len(ch.seen) == 2
    assert all("SETTINGS select_sequential_consistency = 1" in sql for sql in ch.seen)


async def test_at_most_the_limit_of_linked_rows_is_read() -> None:
    ch = _local_ch(
        _version(SUMMARY, "k_sum", "derived", 1),
        *(_link("k_sum", SUMMARY, _id(100 + n)) for n in range(5)),
    )
    got = await reads.derived_sources("o", "ns", SUMMARY, "k_sum", limit=3, ch=ch)
    assert len({s["memory_id"] for s in got} - {SUMMARY}) == 3


async def test_a_summary_of_an_assertion_and_a_tool_result_stands_as_external() -> None:
    ch = _local_ch(
        _version(SUMMARY, "k_sum", "derived", 1),
        _version(ASSERTED, "k_a", "asserted", 1),
        _version(EXTERNAL, "k_e", "external", 1),
        _link("k_sum", SUMMARY, ASSERTED),
        _link("k_sum", SUMMARY, EXTERNAL),
    )
    summary = {"memory_id": SUMMARY, "memory_key": "k_sum", "source_class": "derived"}
    got = await row_standing.as_successor(summary, org="o", namespace="ns", ch=ch)
    assert got == standing.class_standing("external")
    # Without the tool result it stands as `derived`: below the assertion it summarises.
    only = _local_ch(
        _version(SUMMARY, "k_sum", "derived", 1),
        _version(ASSERTED, "k_a", "asserted", 1),
        _link("k_sum", SUMMARY, ASSERTED),
    )
    got = await row_standing.as_successor(summary, org="o", namespace="ns", ch=only)
    assert got == standing.class_standing("derived") < standing.class_standing("asserted")
