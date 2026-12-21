"""The admin check's reads of a tracker source: statements that judge its
configuration against its data, run inside `tracker.source.check` and the
operator CLI under the check's deadline, never on a read path.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Final

from server.tracker.domain.contract import ContractReport
from server.tracker.domain.item_ids import FAMILY_OF_TABLE, end_forms_sql, forms_sql
from server.tracker.domain.scope import CONTAINER_TABLES, ITEM_TABLES
from server.tracker.store.source import qa_intel
from server.tracker.store.source.sql import KIND_TABLES, held_refs

# Ends looked up per statement: bound parameters travel in the statement's URL, which the
# server caps (1 MiB by default).
_IDS_PER_STATEMENT: Final = 8192  # not a setting: the server's URL cap bounds it


def _legs(report: ContractReport, database: str) -> list[str]:
    """One leg per item table (its private rows) and per restricted table the
    source provides, each listing the declared containers it holds."""
    c = "splitByChar('#', source_id)[1]"
    legs = [
        f"SELECT DISTINCT {c} AS c FROM {database}.{table}"
        f" WHERE is_private = 1 AND {c} IN {{containers:Array(String)}}"
        for table in sorted(ITEM_TABLES)
    ]
    legs += [
        f"SELECT DISTINCT {c} AS c FROM {database}.{table}"
        f" WHERE {c} IN {{containers:Array(String)}}"
        for table in sorted(CONTAINER_TABLES)
        if report.provides(table)
    ]
    return legs


async def containers_present(
    credential: str,
    database: str,
    report: ContractReport,
    containers: list[str],
    *,
    max_execution_s: float,
) -> set[str]:
    """Which of `containers` (not empty) hold a private item row or a restricted row in
    the source: one statement over every table that can hold one, in the source's own
    spelling (`report.rewrite`), at most one row per container. Raises what the client
    raises."""
    sql = report.rewrite(" UNION DISTINCT ".join(_legs(report, database)), database)
    rows: list[dict[str, Any]] = await qa_intel.query_rows(
        sql,
        {"containers": list(containers)},
        credential=credential,
        max_execution_s=max_execution_s,
    )
    return {str(r.get("c") or "") for r in rows} & set(containers)


@dataclass(frozen=True)
class DanglingSample:
    """Edges of a sample whose end matches no item row, by reason."""

    sampled: int
    by_reason: dict[str, int] = field(default_factory=dict)

    @property
    def dangling(self) -> int:
        return sum(self.by_reason.values())


def _end_reason(kind: str) -> str:
    """What an unmatched edge end is counted under, by its edge type: `issue`, `change`,
    `restricted` (an incident, case or thread) or `unknown_type`."""
    table = KIND_TABLES.get(kind)
    if table is None:
        return "unknown_type"
    return FAMILY_OF_TABLE.get(table, "restricted")


def _matched_sql(report: ContractReport, database: str) -> str:
    """The ids among `{ids}` (`end_id`) that name a row of a table an edge type names,
    under every form an edge end names the row by (`item_ids.end_forms_sql`), or an
    earlier form of a moved item (`item_aliases`) that no current item row holds
    (`held_refs`), as a read resolves them, across every row: no namespace scope. The
    alias shadows no column the forms read: ClickHouse resolves a name to an alias first."""
    legs = [
        f"SELECT f AS end_id FROM {database}.{table}"
        f" ARRAY JOIN {end_forms_sql(table, upstream=report.has_column(table, 'upstream_id'))}"
        " AS f WHERE f IN {ids:Array(UUID)}"
        for table in sorted(set(KIND_TABLES.values()))
        if report.provides(table) and report.has_column(table, "id")
    ]
    if report.provides("item_aliases"):
        held = held_refs(database, f"(SELECT earlier_source_id FROM {database}.item_aliases)")
        legs.append(
            f"SELECT f AS end_id FROM {database}.item_aliases"
            f" ARRAY JOIN {forms_sql('earlier_source_id')} AS f"
            f" WHERE f IN {{ids:Array(UUID)}} AND earlier_source_id NOT IN ({held})"
        )
    return f"SELECT DISTINCT end_id FROM ({' UNION ALL '.join(legs)})"


async def dangling_edge_sample(
    credential: str,
    database: str,
    report: ContractReport,
    n: int,
    *,
    max_execution_s: float,
) -> DanglingSample:
    """The edges among the first `n` rows of `edges` with an end that matches nothing,
    each counted once under the reason of its first unmatched end, the `to` end first. An
    end matches by the row id of a table an edge type names, by an issue's or PR's
    `source_id` form where its id may follow `upstream_id`, or as an earlier form of a
    moved item; one naming the other visibility form of a current row matches nothing, as
    on a read. Every statement in the source's own spelling. Raises what the client
    raises."""

    async def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return await qa_intel.query_rows(
            report.rewrite(sql, database),
            params,
            credential=credential,
            max_execution_s=max_execution_s,
        )

    if not report.provides("edges"):
        return DanglingSample(sampled=0)
    sample = await rows(
        f"SELECT from_id, to_id, from_type, to_type FROM {database}.edges LIMIT {{n:UInt32}}",
        {"n": n},
    )
    ends = sorted({str(e[k]) for e in sample for k in ("from_id", "to_id")})
    sql = _matched_sql(report, database)
    matched: set[str] = set()
    for i in range(0, len(ends), _IDS_PER_STATEMENT):
        found = await rows(sql, {"ids": ends[i : i + _IDS_PER_STATEMENT]})
        matched.update(str(r["end_id"]) for r in found)
    by_reason: Counter[str] = Counter()
    for e in sample:
        end = next((end for end in ("to", "from") if str(e[f"{end}_id"]) not in matched), None)
        if end is not None:
            by_reason[_end_reason(str(e[f"{end}_type"] or ""))] += 1
    return DanglingSample(sampled=len(sample), by_reason=dict(by_reason))


__all__ = ["DanglingSample", "containers_present", "dangling_edge_sample"]
