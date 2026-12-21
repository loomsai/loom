"""The measures `cost.summary` reads beside the ledger: each namespace's bytes on disk
(one replica's `system.parts`, apportioned by row share) and the ClickHouse CPU of the
calls and source turns a summary's rows record (every replica's `system.query_log`,
joined to the ledger by operation and request id). Index memory is the vector index build rows'
(`server.core.vectors.index.build.graph_bytes_by_namespace`). The handler decides scope
and folds the rows (`server.insights.domain.usage_measures`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Final

from clickhouse_connect.driver.external import ExternalData

from server.core import ch_names, ch_params, pg_mirrors
from server.core.repo_base import _CHClient
from server.insights.store.cost import MODEL_ENTRY_SQL, scan_source, select_dims
from server.insights.store.usage import CPU_SQL, on_every_replica

# The schema's tables keyed by org and namespace whose sort key starts with org, so one
# org's rows are a key range. The others hold no namespace's rows to apportion; the
# reference page names what is left out.
STORAGE_TABLES_SQL: Final = """
SELECT name
FROM system.tables
WHERE database = {db:String} AND engine LIKE '%MergeTree'
  AND (sorting_key = 'org' OR startsWith(sorting_key, 'org,'))
  AND total_rows > 0
  AND name IN (SELECT table FROM system.columns WHERE database = {db:String} AND name = 'org')
  AND name IN (
      SELECT table FROM system.columns WHERE database = {db:String} AND name = 'namespace'
  )
ORDER BY name
"""

# The CPU of each tag `<op> <request id>` a statement carries (a source turn's
# `worker.<name>[.turn] st_<hex>`) over the window, on every replica. A statement keyed to
# another org is left out; an unkeyed one (auth off, or a worker turn without the Postgres
# authority's org key) joins by its tag alone. Private work clears its tag, so it carries
# no id and counts nothing.
_REQUEST_CPU_SQL: Final = f"""
    SELECT splitByChar(' ', log_comment)[1] AS operation,
           splitByChar(' ', log_comment)[2] AS request_id,
           sum({CPU_SQL}) AS cpu_us
    FROM {{source}}
    WHERE event_date >= {{from_d:Date}} AND event_date <= {{to_d:Date}}
      AND type != 'QueryStart'
      AND (quota_key = '' OR startsWith(quota_key, {{org_key:String}}))
      AND position(log_comment, ' ') > 0
    GROUP BY operation, request_id
"""

# The first day of the window each replica's query log holds, the latest of them: compute
# before it is missing on at least one replica.
COMPUTE_FROM_SQL: Final = """
SELECT maxOrNull(first) AS first
FROM (
    SELECT hostName() AS host, min(event_date) AS first
    FROM {source}
    WHERE event_date >= {from_d:Date} AND event_date <= {to_d:Date}
    GROUP BY host
)
"""


async def storage_by_namespace(
    org: str, scope_where: str, scope_params: dict[str, Any], *, ch: _CHClient
) -> dict[str, int]:
    """Each namespace's bytes on disk in `STORAGE_TABLES_SQL`'s tables, in one statement:
    per table, each active part's `bytes_on_disk` times the share of its rows that are the
    namespace's, so the namespaces of a part sum to its bytes. `scope_where` is the
    summary's own fragment on `namespace`. One replica's copy (the one that answers); rows
    a lightweight delete masked count in the part but in no namespace until it merges. A
    mirror's rows are counted as they stand, with no barrier: a stale row holds as many
    bytes."""
    db = ch_names.database()
    tables = [str(r["name"]) for r in await ch.query_all(STORAGE_TABLES_SQL, {"db": db})]
    if not tables:
        return {}
    params: dict[str, Any] = {**scope_params, "org": org, "db": db}
    branches = []
    for i, table in enumerate(tables):
        params[f"t{i}"] = table
        branches.append(
            f"""
            SELECT toString(c.namespace) AS namespace, sum(c.n * p.bytes_on_disk / p.rows) AS bytes
            FROM (
                SELECT _part AS part, namespace, count() AS n
                FROM {ch_names.quote(db)}.{ch_names.quote(table)}
                WHERE org = {{org:String}}{scope_where}
                GROUP BY part, namespace
            ) AS c
            INNER JOIN (
                SELECT name AS part, rows, bytes_on_disk
                FROM system.parts
                WHERE database = {{db:String}} AND table = {{t{i}:String}} AND active AND rows > 0
            ) AS p USING part
            GROUP BY namespace"""
        )
    sql = (
        "SELECT namespace, toInt64(round(sum(bytes))) AS bytes FROM ("
        + " UNION ALL ".join(branches)
        + ") GROUP BY namespace"
    )
    with pg_mirrors.source_read():
        rows = await ch.query_all(sql, params)
    return {str(r["namespace"]): int(r["bytes"]) for r in rows}


def compute_sql(where: str, *, dims: Sequence[str], keys: str, include_marked: bool) -> str:
    """CPU seconds per `dims` of the window's ledger rows `where` admits, each row joined to
    the statements tagged with its operation and request id. Grouped, it answers only the
    tuples the term `keys` admits (the summary's rows, as `compute_rows` binds them) and
    the total, the row with `whole` 1. `compute_cpu_s` counts a call in each row its ledger
    rows fall in: like `ops`, in each `idp_group` or `model` row it belongs to. The total
    counts it once."""
    keyed = select_dims([d for d in dims if d not in ("model", "operation")])
    if "model" in dims:
        model = f"arrayJoin(arrayMap(x -> tupleElement(x, 'model'), {MODEL_ENTRY_SQL})) AS model"
        keyed = ", ".join(filter(None, [keyed, model]))
    grouped = ", ".join(dims)
    named = "".join(f", {d}" for d in dims if d != "operation")
    # Ungrouped, each call is one row of the join already.
    once = "row_number() OVER (PARTITION BY request_id, operation) = 1" if dims else "true"
    cpu = "toFloat64(sum(c.cpu_us)) / 1e6"
    if dims:
        # `grouping` is 1 on the row aggregated over every dimension: the total.
        selected = (
            f"{grouped}, grouping({dims[0]}) AS whole, "
            f"if(whole = 1, toFloat64(sumIf(c.cpu_us, r.once)) / 1e6, {cpu}) AS compute_cpu_s"
        )
        grouping = f"GROUP BY GROUPING SETS (({grouped}), ()) HAVING whole = 1 OR {keys}"
    else:
        selected, grouping = f"1 AS whole, {cpu} AS compute_cpu_s", ""
    # The org's rows build the join's table: they are fewer than the log's statements.
    return f"""
        SELECT {selected}
        FROM ({_REQUEST_CPU_SQL}) AS c
        INNER JOIN (
            SELECT request_id, operation{named}, {once} AS once
            FROM (
                SELECT DISTINCT request_id, operation{", " + keyed if keyed else ""}
                FROM {scan_source(dims)}
                WHERE org = {{org:String}}
                  AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
                  AND request_id != ''
                  {"" if include_marked else "AND mirror_marked = 0"}
                  {where}
            )
        ) AS r USING (request_id, operation)
        {grouping}
    """


async def compute_rows(
    where: str,
    params: dict[str, Any],
    *,
    dims: Sequence[str],
    of_rows: Sequence[Mapping[str, Any]],
    include_marked: bool,
    groups: ExternalData | None,
    ch: _CHClient,
) -> tuple[list[dict[str, Any]], float]:
    """`compute_sql`'s rows of the dimension tuples `of_rows` hold, so the read returns no
    more rows than the summary did, and its total, each call counted once; `params` are the
    summary's, `org` among them, and `groups` the table its scan sent (`cost.scan_table`).
    The tuples, each as text, are bound in as many parameters as they need, each within one
    form field (`ch_params.one_of`)."""
    bound = {**params, "org_key": f"{params['org']}:"}
    keys = ""
    if dims:
        texts = ", ".join(f"toString({d})" for d in dims)
        tuples = [[str(r[d]) for d in dims] for r in of_rows]
        keys, key_params = ch_params.one_of(f"[{texts}]", tuples, "keys", of="Array(String)")
        bound.update(key_params)
    sql = compute_sql(where, dims=dims, keys=keys, include_marked=include_marked)
    found = await on_every_replica(ch, sql, "system.query_log", bound, external_data=groups)
    rows = [r for r in found if not dims or not r["whole"]]
    total = sum(float(r["compute_cpu_s"]) for r in found if r["whole"])
    return rows, round(total, 6)


async def compute_from(from_date: date, to_date: date, *, ch: _CHClient) -> date | None:
    """`COMPUTE_FROM_SQL`'s day, or None when no replica's log holds a day of the window."""
    rows = await on_every_replica(
        ch, COMPUTE_FROM_SQL, "system.query_log", {"from_d": from_date, "to_d": to_date}
    )
    first = rows[0]["first"] if rows else None
    return first if isinstance(first, date) else None
