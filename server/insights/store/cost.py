"""The cost plane's statements: the daily roll-up (`agent_cost_rollup_daily`,
refreshed once a minute) with the live tail of the `agent_events` rows past
each month's mark, the 24 h spend reads behind `cost.budget_status`, and the
agent turn ledger (`agent_turn_usage`). The handlers decide scope and fold the
rows."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from server.core import write_deadline
from server.core.errors import BackendUnavailableError
from server.core.event_source import ALL_EVENTS
from server.core.repo_base import _CHClient, _default_client

# The roll-up's grain and state columns, and the same
# aggregation as the refreshable view's SELECT, for the live tail.
ROLLUP_DIMS = "org, namespace, agent, day, operation"
ROLLUP_STATES = (
    "cost_usd_state, tokens_state, embed_tokens_state, ops_state, errors_state, "
    "latency_sum_state, latency_quantile_state, marked_cost_usd_state, "
    "marked_tokens_state, marked_embed_tokens_state, marked_ops_state"
)
TAIL_STATES = (
    "sumStateIf(upstream_cost_usd, mirror_marked = 0) AS cost_usd_state, "
    "sumStateIf(toUInt64(input_tokens) + toUInt64(output_tokens), mirror_marked = 0) "
    "AS tokens_state, "
    "sumStateIf(toUInt64(embedding_tokens), mirror_marked = 0) AS embed_tokens_state, "
    "countStateIf(mirror_marked = 0) AS ops_state, "
    "sumStateIf(toUInt64(1), mirror_marked = 0 AND success = false) AS errors_state, "
    "sumStateIf(toUInt64(latency_ms), mirror_marked = 0) AS latency_sum_state, "
    "quantilesStateIf(0.5, 0.95, 0.99)(latency_ms, mirror_marked = 0) AS latency_quantile_state, "
    "sumStateIf(upstream_cost_usd, mirror_marked != 0) AS marked_cost_usd_state, "
    "sumStateIf(toUInt64(input_tokens) + toUInt64(output_tokens), mirror_marked != 0) "
    "AS marked_tokens_state, "
    "sumStateIf(toUInt64(embedding_tokens), mirror_marked != 0) AS marked_embed_tokens_state, "
    "countStateIf(mirror_marked != 0) AS marked_ops_state"
)

# The exact-prompt response cache's ledger reading. memory.ask rows carry
# `out_llm_cache_hits` and `out_llm_cache_saved_usd` in `args` (event_args projection); a row
# without the key (other ops) reads 0 under `toUInt64OrZero` / `toFloat64OrZero`. The roll-up
# has no args, so on that path this is its own statement over the window's memory.ask rows
# (bounded by the same org / namespace / date predicates as the readout).
CACHE_SELECT = (
    "sumIf(toUInt64OrZero(args['out_llm_cache_hits']), mirror_marked = 0) AS cache_hits, "
    "sumIf(toFloat64OrZero(args['out_llm_cache_saved_usd']), mirror_marked = 0) AS cache_saved_usd"
)

# The optional equality filters of a summary: (column, bound parameter).
_SUMMARY_FILTERS = (
    ("agent", "agent"),
    ("operation", "op"),
    ("user_id", "uid"),
    ("traffic_class", "tclass"),
    ("instance_label", "ilabel"),
)

TURN_USAGE_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "message_id",
    "consumer",
    "model",
    "input_tokens",
    "cache_read_tokens",
    "cache_creation_5m_tokens",
    "cache_creation_1h_tokens",
    "output_tokens",
    "cost_usd",
    "priced",
    "turn_at",
)


def summary_where(
    org: str,
    from_date: date,
    to_date: date,
    *,
    namespace: str | None,
    scope_where: str,
    scope_params: dict[str, Any],
    filters: dict[str, str | None],
) -> tuple[str, dict[str, Any]]:
    """The predicate every summary statement shares, after `org` and the date
    window: the namespace when one is named, else the caller's scope; then each
    set equality filter (`agent`, `operation`, `user_id`, `traffic_class`,
    `instance_label`)."""
    where = ""
    params: dict[str, Any] = {"org": org, "from_d": from_date, "to_d": to_date}
    if namespace:
        where += " AND namespace = {ns:String}"
        params["ns"] = namespace
    else:
        where += scope_where
        params.update(scope_params)
    for column, name in _SUMMARY_FILTERS:
        value = filters.get(column)
        if value is not None:
            where += f" AND {column} = {{{name}:String}}"
            params[name] = value
    return where, params


async def summary_rows(
    where: str,
    params: dict[str, Any],
    *,
    dims: Sequence[str],
    scan: bool,
    include_cache: bool,
    include_marked: bool,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The summary grouped by `dims`, at most 5000 rows by ops. `scan` reads
    `agent_events` directly (the events-only dimensions and filters; with
    `include_cache` the cache columns too); otherwise the roll-up's states for
    the window UNION ALL the same aggregation over the events it has not
    folded, merged (`_rollup_summary_rows`)."""
    ch = ch or _default_client()
    if not scan:
        return await _rollup_summary_rows(
            where, params, dims=dims, include_marked=include_marked, ch=ch
        )
    group_by_sql = ", ".join(dims)
    # per-event rows: plain sum/count/quantiles; `day = toDate(ts)` keeps day grouping
    select_dims_scan = ", ".join(
        "toDate(ts) AS day"
        if d == "day"
        else ("traffic_class AS traffic_class" if d == "traffic_class" else d)
        for d in dims
    )
    base_select = (
        "sum(upstream_cost_usd)                          AS cost_usd, "
        "sum(toUInt64(input_tokens) + toUInt64(output_tokens)) AS tokens, "
        "sum(toUInt64(embedding_tokens))                 AS embed_tokens, "
        "count()                                         AS ops, "
        "countIf(mirror_marked = 0 AND success = false) AS errors, "
        "quantilesIf(0.5, 0.95, 0.99)(latency_ms, mirror_marked = 0) AS lat_q"
        + (", " + CACHE_SELECT if include_cache else "")
    )
    sql = f"""
        SELECT {select_dims_scan + (", " if select_dims_scan else "")}{base_select}
        FROM {ALL_EVENTS}
        WHERE org = {{org:String}}
          AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
          {"" if include_marked else "AND mirror_marked = 0"}
          {where}
        {("GROUP BY " + group_by_sql) if group_by_sql else ""}
        HAVING ops > 0
        ORDER BY ops DESC
        LIMIT {SUMMARY_LIMIT}
    """
    return list(await ch.query_all(sql, params=params))


# The rollup's marks: one sentinel row per month (every key '' and day = the
# first of the month) holding where that month's fold stopped (`ingested_hwm`)
# and T, the `ts` at or before which the pre-cutover query folded every row it
# counts (`ts_hwm`). A prefix read on the sort key.
_SENTINEL = "org = '' AND namespace = '' AND agent = '' AND operation = ''"
_MARKS_SQL = f"""
    SELECT toStartOfMonth(now('UTC')) AS this_month,
           groupArray((day, mark, since)) AS marks
    FROM (
        SELECT day, max(ingested_hwm) AS mark, max(ts_hwm) AS since
        FROM loom.agent_cost_rollup_daily
        WHERE {_SENTINEL} AND day >= toStartOfMonth(now('UTC')) - toIntervalMonth(1)
        GROUP BY day
    )
"""

# Tries before BACKEND_UNAVAILABLE when a refresh lands between the marks read and the scan.
SUMMARY_ATTEMPTS = 3  # not a setting: the caller's resend is the next try
SUMMARY_LIMIT = 5000  # not a setting: the row cap the op's wire model states
_ZERO = datetime(1970, 1, 1, tzinfo=UTC)

Marks = dict[date, tuple[datetime, datetime]]


async def rollup_marks(ch: _CHClient) -> tuple[date, Marks]:
    """The ClickHouse clock's current month and the window months' marks,
    {month: (ingested_hwm, ts_hwm)}. A month with no sentinel is absent."""
    row = await ch.query_one(_MARKS_SQL)
    assert row is not None  # an aggregate without GROUP BY answers one row
    return row["this_month"], {d: (_utc(m), _utc(t)) for d, m, t in row["marks"]}


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _rollup_summary_rows(
    where: str,
    params: dict[str, Any],
    *,
    dims: Sequence[str],
    include_marked: bool,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """The rollup's rows UNION ALL the events it has not folded, in one
    statement. Its rollup branch reads the rows and the window months'
    sentinels in one scan, so the marks it returns describe exactly the rollup
    rows it read; the tail takes the marks read just before as parameters. When
    the two agree every event is counted once; when a refresh landed between
    them the statement runs again."""
    sql = _rollup_summary_sql(where, dims=dims, include_marked=include_marked)
    for _ in range(SUMMARY_ATTEMPTS):
        this_month, marks = await rollup_marks(ch)
        last_month = _month_before(this_month)
        last_mark = marks.get(last_month, (_ZERO, _ZERO))[0]
        this_mark = marks.get(this_month, (_ZERO, _ZERO))[0]
        since = max((t for _, t in marks.values()), default=_ZERO)
        rows = await ch.query_all(
            sql,
            params={
                **params,
                "last_month": last_month,
                "this_month": this_month,
                "last_mark": last_mark,
                "this_mark": this_mark,
                "since": since,
            },
        )
        seen = {
            r["mark_month"]: (_utc(r["mark"]), _utc(r["mark_since"])) for r in rows if r["is_mark"]
        }
        if seen == marks:
            return [r for r in rows if not r["is_mark"]][:SUMMARY_LIMIT]
    raise BackendUnavailableError(
        "the cost rollup refreshed during each read of cost.summary; resend the call"
    )


def _month_before(month: date) -> date:
    return (month - timedelta(days=1)).replace(day=1)


def _rollup_summary_sql(where: str, *, dims: Sequence[str], include_marked: bool) -> str:
    select_dims = ", ".join(dims)
    marked_cost = " + sumMerge(marked_cost_usd_state)" if include_marked else ""
    marked_tokens = " + sumMerge(marked_tokens_state)" if include_marked else ""
    marked_embed = " + sumMerge(marked_embed_tokens_state)" if include_marked else ""
    marked_ops = " + countMerge(marked_ops_state)" if include_marked else ""
    base_select = (
        f"sumMerge(cost_usd_state){marked_cost} AS cost_usd, "
        f"sumMerge(tokens_state){marked_tokens} AS tokens, "
        f"sumMerge(embed_tokens_state){marked_embed} AS embed_tokens, "
        f"countMerge(ops_state){marked_ops} AS ops, "
        "sumMerge(errors_state)        AS errors, "
        "quantilesMerge(0.5, 0.95, 0.99)(latency_quantile_state) AS lat_q"
    )
    # A sentinel groups apart from the data (`is_mark`, and its month), sorts
    # first and is kept whatever its counts, so neither HAVING nor LIMIT drops
    # it; LIMIT adds room for the two window months' sentinels.
    group_by = ", ".join([*dims, "is_mark", "mark_month"])
    return f"""
        SELECT {select_dims + (", " if select_dims else "")}{base_select},
               org = '' AS is_mark,
               if(org = '', day, toDate(0)) AS mark_month,
               max(ingested_hwm) AS mark,
               max(ts_hwm) AS mark_since
        FROM (
            SELECT {ROLLUP_DIMS}, {ROLLUP_STATES}, ingested_hwm, ts_hwm
            FROM loom.agent_cost_rollup_daily
            WHERE (org = {{org:String}} AND day BETWEEN {{from_d:Date}} AND {{to_d:Date}} {where})
               OR ({_SENTINEL} AND day BETWEEN {{last_month:Date}} AND {{this_month:Date}})
            UNION ALL
            SELECT org, namespace, agent, toDate(ts) AS day, operation, {TAIL_STATES},
                   toDateTime64(0, 3) AS ingested_hwm, toDateTime64(0, 3) AS ts_hwm
            FROM {ALL_EVENTS}
            WHERE org = {{org:String}}
              AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
              AND ts > {{since:DateTime64(3)}}
              AND ((ts >= toDateTime64({{last_month:Date}}, 3, 'UTC')
                    AND ts < toDateTime64({{this_month:Date}}, 3, 'UTC')
                    AND ingested_at > {{last_mark:DateTime64(3)}})
                OR (ts >= toDateTime64({{this_month:Date}}, 3, 'UTC')
                    AND ts < toDateTime64({{this_month:Date}} + toIntervalMonth(1), 3, 'UTC')
                    AND ingested_at > {{this_mark:DateTime64(3)}}))
              {where}
            GROUP BY {ROLLUP_DIMS}
        )
        GROUP BY {group_by}
        HAVING ops > 0 OR is_mark
        ORDER BY is_mark DESC, ops DESC
        LIMIT {SUMMARY_LIMIT + 2}
    """


async def ask_cache_totals(
    where: str, params: dict[str, Any], *, ch: _CHClient | None = None
) -> tuple[int, float]:
    """(hits, saved USD) of the response cache over the window's memory.ask rows:
    the roll-up path's one extra statement (7 days org-wide over ~500k rows:
    ~10 MB, ~100 ms; a namespace-scoped read is a PK-prefix fraction)."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
            SELECT {CACHE_SELECT}
            FROM {ALL_EVENTS}
            WHERE org = {{org:String}}
              AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
              AND operation = 'memory.ask'
              {where}
        """,
        params=params,
    )
    if not rows:
        return 0, 0.0
    return int(rows[0].get("cache_hits") or 0), float(rows[0].get("cache_saved_usd") or 0.0)


async def org_spend_24h(
    org: str, scope_where: str, scope_params: dict[str, Any], *, ch: _CHClient | None = None
) -> tuple[float, int]:
    """(24 h spend, namespaces that spent) over the caller's scope of the org."""
    ch = ch or _default_client()
    row = await ch.query_one(
        f"""
        SELECT sum(upstream_cost_usd) AS spent,
               countDistinct(namespace) AS ns_count
        FROM {ALL_EVENTS}
        WHERE org = {{org:String}}
          AND upstream_cost_usd > 0
          AND ts > now() - INTERVAL 1 DAY
          {scope_where}
        """,
        params={"org": org, **scope_params},
    )
    return float((row or {}).get("spent") or 0.0), int((row or {}).get("ns_count") or 0)


async def insert_turn_usage(rows: list[list[Any]], *, ch: Any = None) -> None:
    """Append priced turns to the ledger (ReplacingMergeTree on session + message),
    columns in `TURN_USAGE_COLUMNS` order; async, not awaited server-side."""
    ch = ch or _default_client()
    # The driver's insert skips CHClient's deadline check, so it is made here.
    write_deadline.check("a turn usage insert")
    await ch.client.insert(
        "loom.agent_turn_usage",
        rows,
        column_names=list(TURN_USAGE_COLUMNS),
        settings={"async_insert": 1, "wait_for_async_insert": 0},
    )


async def recorded_turn_times(
    org: str, namespace: str, session_id: str, message_ids: list[str], *, ch: Any = None
) -> dict[str, datetime]:
    """The time each of the session's `message_ids` is recorded with: its
    newest version's, the one a FINAL read sees, whatever has merged."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT message_id, argMax(turn_at, version) AS recorded_at
        FROM loom.agent_turn_usage
        WHERE org = {org:String} AND namespace = {ns:String} AND session_id = {sid:String}
          AND message_id IN {ids:Array(String)}
        GROUP BY message_id
        """,
        params={"org": org, "ns": namespace, "sid": session_id, "ids": message_ids},
    )
    # ClickHouse hands back naive UTC.
    return {r["message_id"]: r["recorded_at"].replace(tzinfo=UTC) for r in rows}


async def agent_summary_rows(
    org: str,
    from_date: date,
    to_date: date,
    *,
    dims: Sequence[str],
    namespace: str | None,
    scope_where: str,
    scope_params: dict[str, Any],
    agent: str | None,
    consumer: str | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The turn ledger grouped by `dims` (FINAL), at most 5000 rows by cost."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "from_d": from_date, "to_d": to_date}
    where = ""
    if namespace:
        where += " AND namespace = {ns:String}"
        params["ns"] = namespace
    else:
        where += scope_where
        params.update(scope_params)
    if agent is not None:
        where += " AND agent = {agent:String}"
        params["agent"] = agent
    if consumer is not None:
        where += " AND consumer = {consumer:String}"
        params["consumer"] = consumer
    select_dims = ", ".join("toDate(turn_at) AS day" if d == "day" else d for d in dims)
    group_by = ", ".join(dims)
    sql = f"""
        SELECT {select_dims + (", " if select_dims else "")}
               count()                                   AS turns,
               uniqExact(session_id)                     AS sessions,
               sum(toUInt64(input_tokens))               AS input_tokens,
               sum(toUInt64(cache_read_tokens))          AS cache_read_tokens,
               sum(toUInt64(cache_creation_5m_tokens) + toUInt64(cache_creation_1h_tokens))
                                                         AS cache_write_tokens,
               sum(toUInt64(output_tokens))              AS output_tokens,
               sum(cost_usd)                             AS cost_usd,
               countIf(priced = false)                   AS unpriced_turns
        FROM loom.agent_turn_usage FINAL
        WHERE org = {{org:String}}
          AND toDate(turn_at) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
          {where}
        {("GROUP BY " + group_by) if group_by else ""}
        ORDER BY cost_usd DESC
        LIMIT 5000
    """
    return list(await ch.query_all(sql, params=params))
