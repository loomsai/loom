"""The cost plane's statements: the daily roll-up (`agent_cost_rollup_daily`,
refreshed once a minute) with the live tail of the `agent_events` rows past
each month's mark, the 24 h spend reads behind `cost.budget_status`, and the
agent turn ledger (`agent_turn_usage`). The handlers decide scope and fold the
rows."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from clickhouse_connect.driver.external import ExternalData

from server.core import pg, pg_groups, write_deadline
from server.core.errors import BackendUnavailableError, ScopeTooLargeError
from server.core.event_source import ALL_EVENTS
from server.core.naming import ANONYMOUS_IDS
from server.core.repo_base import _CHClient, _default_client
from server.observability.budget import SPEND_SINCE_SQL
from server.settings import settings

# The roll-up's grain, its state columns with each one's aggregate type, and the same
# aggregation as the refreshable view's SELECT, for the live tail.
ROLLUP_DIMS = "org, namespace, agent, day, operation"
_STATE_TYPES = (
    ("cost_usd_state", "sum, Decimal(18, 6)"),
    ("tokens_state", "sum, UInt64"),
    ("embed_tokens_state", "sum, UInt64"),
    ("ops_state", "count"),
    ("errors_state", "sum, UInt64"),
    ("latency_sum_state", "sum, UInt64"),
    ("latency_quantile_state", "quantiles(0.5, 0.95, 0.99), UInt32"),
    ("marked_cost_usd_state", "sum, Decimal(18, 6)"),
    ("marked_tokens_state", "sum, UInt64"),
    ("marked_embed_tokens_state", "sum, UInt64"),
    ("marked_ops_state", "count"),
)
ROLLUP_STATES = ", ".join(name for name, _ in _STATE_TYPES)
# Each state with no event in it, for the summary's leg that adds the unpriced count
# alone: a constant, so the leg reads no column for it.
_NO_STATES = ", ".join(
    f"defaultValueOfTypeName('AggregateFunction({kind})') AS {name}" for name, kind in _STATE_TYPES
)
# The value that leg gives each key of the grain after `org` the caller does not group by.
_UNGROUPED = {"namespace": "''", "agent": "''", "day": "toDate(0)", "operation": "''"}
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
def _cache_select(counted: str) -> str:
    return (
        f"sumIf(toUInt64OrZero(args['out_llm_cache_hits']), {counted}) AS cache_hits, "
        f"sumIf(toFloat64OrZero(args['out_llm_cache_saved_usd']), {counted}) AS cache_saved_usd"
    )


CACHE_SELECT = _cache_select("mirror_marked = 0")

# One entry per model an op called: its own `cost_by_model`, or, for a row written without
# one (no model call, or a build that does not write the column), the row's totals under
# its `model`, the booking that row always had. The element types hold no LowCardinality,
# which `if` cannot take inside a tuple.
_ENTRY_TYPE = (
    "Tuple(model String, kind String, calls UInt32, input UInt64, cache_read UInt64, "
    "cache_write UInt64, output UInt64, cost Decimal(18, 6), unpriced UInt32)"
)
MODEL_ENTRY_SQL: Final = (
    "if(empty(cost_by_model), "
    "[CAST(tuple(toString(model), 'llm', toUInt32(llm_calls), toUInt64(input_tokens), "
    "toUInt64(0), toUInt64(0), toUInt64(output_tokens), upstream_cost_usd, "
    "toUInt32(unpriced_calls)), "
    f"'{_ENTRY_TYPE}')], CAST(cost_by_model, 'Array({_ENTRY_TYPE})'))"
)

# The search and fetch reads whose rows can be evidence. `out_hits` also rides admin and
# listing reads (`grants.list`, `namespace.*`, `insights.query`, `help.search`), which are
# no evidence.
READ_OPS: Final = (
    "search.query",
    "memory.search",
    "memory.get",
    "memory.bulk_get",
    "knowledge.search",
    "knowledge.get",
    "knowledge.grep",
    "code.search",
    "code.symbol",
    "facts.traverse",
)
# A read that answered nothing: a single-row read that missed, a bulk read that found none,
# a sectioned search with no hit, or an empty found list (an abstention reads "0").
EMPTY_CALL_SQL: Final = (
    "(operation IN {read_ops:Array(String)} AND (args['out_found'] = 'false' "
    "OR args['out_found_n'] = '0' OR args['out_section_hits'] = '0' OR args['out_hits'] = '0'))"
)
# A read that returned at least one item. A read whose answer records neither is neither.
EVIDENCE_CALL_SQL: Final = (
    "(operation IN {read_ops:Array(String)} AND (args['out_found'] = 'true' "
    "OR toUInt64OrZero(args['out_found_n']) > 0 "
    "OR toUInt64OrZero(args['out_section_hits']) > 0 "
    "OR toUInt64OrZero(args['out_hits']) > 0))"
)
# Each turn dimension's group key: the ids that name nothing ('' and '-') fold into the
# undeclared group ''. Column names come from this closed map only.
_ANONYMOUS = ", ".join(f"'{v}'" for v in ANONYMOUS_IDS)
_TURN_KEY_SQL: Final[dict[str, str]] = {
    d: f"if({d} IN ({_ANONYMOUS}), '', {d})" for d in ("prompt_id", "run_id", "session_id")
}
# The turn ledger's computed dimensions: `day` is the turn's date, and `prompt_id` groups
# under `turn_prompt` with the undeclared ids folded, an alias that does not shadow the column.
_AGENT_DIM_SQL: Final = {
    "day": "toDate(turn_at) AS day",
    "prompt_id": f"{_TURN_KEY_SQL['prompt_id']} AS turn_prompt",
}
_AGENT_DIM_GROUP: Final = {"prompt_id": "turn_prompt"}

# The scan's expression of each dimension other than `day` that is not its own column.
_SCAN_DIM_SQL: Final = {
    "source": "args['source_id'] AS source",
    "idp_group": "g.idp_group AS idp_group",
}

# Each of the org's identity-provider groups, `group:<id>`, by member subject, as grants
# read them (`server.auth.sharing`): the membership at read time, since no history is
# kept. A caller in no group reads ''.
GROUP_JOIN: Final = """
    LEFT JOIN (
        SELECT arrayJoin(members) AS member, concat('group:', group_id) AS idp_group
        FROM loom.principal_groups FINAL
        WHERE org = {org:String} AND NOT deleted
    ) AS g ON g.member = e.subject
"""
# Under the Postgres authority: the head's memberships, which `scan_table` sends.
HEAD_GROUP_JOIN: Final = """
    LEFT JOIN (
        SELECT member, concat('group:', group_id) AS idp_group FROM memberships
    ) AS g ON g.member = e.subject
"""


def select_dims(dims: Iterable[str]) -> str:
    """`dims` as a SELECT list, each under its own name: `day` read as the date of `ts`,
    a scan's `source` and `idp_group` as `_SCAN_DIM_SQL` reads them, any other its
    column."""
    return ", ".join("toDate(ts) AS day" if d == "day" else _SCAN_DIM_SQL.get(d, d) for d in dims)


def scan_source(dims: Sequence[str]) -> str:
    """Both ledger streams as `e`, with the group membership when `idp_group` is grouped:
    under the Postgres authority the head's, which the read sends (`scan_table`)."""
    if "idp_group" not in dims:
        return f"{ALL_EVENTS} AS e"
    return f"{ALL_EVENTS} AS e" + (HEAD_GROUP_JOIN if pg.enabled() else GROUP_JOIN)


async def scan_table(org: str, dims: Sequence[str]) -> ExternalData | None:
    """The external table a read of `scan_source(dims)` sends beside the statement: under
    the Postgres authority, grouped by `idp_group`, the org's memberships from the head as
    `memberships`; None otherwise. A table goes in the request's body, which no form field
    limit bounds and the query log does not keep. A request builds it once and passes it to
    each of its reads (`summary_rows`, `usage_measures.compute_rows`). An org past
    `cost_group_members_ceiling_rows` member rows (0: no ceiling) is refused on a count of
    them, before their text is built, so a request's time and the text it holds stay
    bounded."""
    if "idp_group" not in dims or not pg.enabled():
        return None
    ceiling = settings.cost_group_members_ceiling_rows
    text = await pg_groups.memberships(org, at_most=ceiling or None)
    if text is None:
        raise ScopeTooLargeError(
            f"The org's identity-provider groups hold more than {ceiling:,} member rows, too "
            "many to read for a summary grouped by idp_group. Group by other dimensions.",
            field="group_by",
            ceiling=ceiling,
        )
    return ExternalData(
        file_name="memberships",
        data=text.encode(),
        fmt="JSONEachRow",
        structure=["member String", "group_id String"],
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
    "prompt_id",
    "reasoning_tokens",
)


def namespace_scope(namespace: str) -> tuple[str, dict[str, Any]]:
    """The scope fragment, and its parameters, of a summary of one namespace."""
    return " AND namespace = {ns:String}", {"ns": namespace}


def summary_where(
    org: str,
    from_date: date,
    to_date: date,
    *,
    scope_where: str,
    scope_params: dict[str, Any],
    filters: dict[str, str | None],
) -> tuple[str, dict[str, Any]]:
    """The predicate every summary statement shares, after `org` and the date
    window: the scope (`namespace_scope`, or the caller's org-wide one), then each
    set equality filter (`agent`, `operation`, `user_id`, `traffic_class`,
    `instance_label`)."""
    where = scope_where
    params: dict[str, Any] = {"org": org, "from_d": from_date, "to_d": to_date, **scope_params}
    for column, name in _SUMMARY_FILTERS:
        value = filters.get(column)
        if value is not None:
            where += f" AND {column} = {{{name}:String}}"
            params[name] = value
    return where, params


def _unpriced(include_marked: bool) -> str:
    """The rows of an op that called a model with no price: a marked op's only with
    `include_marked`, since a marked op's model goes to a platform admin alone."""
    return "unpriced_calls > 0" + ("" if include_marked else " AND mirror_marked = 0")


async def summary_rows(
    where: str,
    params: dict[str, Any],
    *,
    dims: Sequence[str],
    scan: bool,
    include_cache: bool,
    include_marked: bool,
    unpriced_marked: bool,
    groups: ExternalData | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The summary grouped by `dims`, at most 5000 rows by ops. `scan` reads
    `agent_events` directly (the events-only dimensions and filters; with
    `include_cache` the cache columns too); otherwise the roll-up's states for
    the window UNION ALL the same aggregation over the events it has not
    folded, merged (`_rollup_summary_rows`). Each row's `unpriced_ops` counts its
    ops that called a model with no price: on the roll-up, a marked op's only with
    `unpriced_marked`; a scan counts every op it reads. A scan sends `groups`, the request's
    `scan_table`."""
    ch = ch or _default_client()
    if not scan:
        return await _rollup_summary_rows(
            where,
            params,
            dims=dims,
            include_marked=include_marked,
            unpriced_marked=unpriced_marked,
            ch=ch,
        )
    if "model" in dims:
        sql = _model_scan_sql(
            where, dims=dims, include_cache=include_cache, include_marked=include_marked
        )
        return list(await ch.query_all(sql, params=params, external_data=groups))
    group_by_sql = ", ".join(dims)
    # per-event rows: plain sum/count/quantiles; `day = toDate(ts)` keeps day grouping
    select_dims_scan = select_dims(dims)
    base_select = (
        "sum(upstream_cost_usd)                          AS cost_usd, "
        "sum(toUInt64(input_tokens) + toUInt64(output_tokens)) AS tokens, "
        "sum(toUInt64(embedding_tokens))                 AS embed_tokens, "
        "count()                                         AS ops, "
        "countIf(mirror_marked = 0 AND success = false) AS errors, "
        "quantilesIf(0.5, 0.95, 0.99)(latency_ms, mirror_marked = 0) AS lat_q, "
        "sum(toUInt64(response_tokens))                  AS response_tokens, "
        "countIf(unpriced_calls > 0)                    AS unpriced_ops"
        + (", " + CACHE_SELECT if include_cache else "")
    )
    sql = f"""
        SELECT {select_dims_scan + (", " if select_dims_scan else "")}{base_select}
        FROM {scan_source(dims)}
        WHERE org = {{org:String}}
          AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
          {"" if include_marked else "AND mirror_marked = 0"}
          {where}
        {("GROUP BY " + group_by_sql) if group_by_sql else ""}
        HAVING ops > 0
        ORDER BY ops DESC
        LIMIT {SUMMARY_LIMIT}
    """
    return list(await ch.query_all(sql, params=params, external_data=groups))


async def turn_rows(
    where: str,
    params: dict[str, Any],
    *,
    dim: str,
    include_cache: bool,
    include_marked: bool,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The summary by turn, run or session (`dim`), at most 5000 groups: the undeclared
    group first, then the most recently started. `where` and `params` come from
    `summary_where`, so a group sums only the rows in the caller's scope. Each row carries
    the summary's columns and `turn_key`, `start_ms` (its first call's start), `evidence_ms`
    (the earliest end of a read that returned items) with `evidence_calls`, `calls`,
    `calls_empty`, `loom_ms` and `provider_wait_ms` over its calls, and `op_counts`, the
    (ops, counts) map of its operations."""
    assert dim in _TURN_KEY_SQL, dim
    ch = ch or _default_client()
    wait = "toFloat64OrZero(args['out_provider_wait_ms'])"
    # `ts` is written when the call ends, so `ts` less its latency is when it started.
    # Time sums the calls alone: a worker row records no provider wait, and its latency
    # spans its model calls or sits inside that of the request that ran it inline. The
    # undeclared group sorts first, so the cap never drops it: its first row is often the
    # window's oldest.
    sql = f"""
        SELECT {_TURN_KEY_SQL[dim]} AS turn_key,
               min(toUnixTimestamp64Milli(ts) - toInt64(latency_ms)) AS start_ms,
               minIf(toUnixTimestamp64Milli(ts), success AND {EVIDENCE_CALL_SQL}) AS evidence_ms,
               countIf(success AND {EVIDENCE_CALL_SQL}) AS evidence_calls,
               count() AS ops,
               countIf(kind = 'request') AS calls,
               countIf(kind = 'request' AND success AND {EMPTY_CALL_SQL}) AS calls_empty,
               countIf(mirror_marked = 0 AND success = false) AS errors,
               sum(upstream_cost_usd) AS cost_usd,
               sum(toUInt64(input_tokens) + toUInt64(output_tokens)) AS tokens,
               sum(toUInt64(embedding_tokens)) AS embed_tokens,
               sum(toUInt64(response_tokens)) AS response_tokens,
               sumIf({wait}, kind = 'request') AS provider_wait_ms,
               sumIf(greatest(toFloat64(latency_ms) - {wait}, 0), kind = 'request') AS loom_ms,
               quantilesIf(0.5, 0.95, 0.99)(latency_ms, mirror_marked = 0) AS lat_q,
               countIf(unpriced_calls > 0) AS unpriced_ops,
               sumMap([toString(operation)], [toUInt64(1)]) AS op_counts
               {", " + CACHE_SELECT if include_cache else ""}
        FROM {ALL_EVENTS}
        WHERE org = {{org:String}}
          AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
          {"" if include_marked else "AND mirror_marked = 0"}
          {where}
        GROUP BY turn_key
        ORDER BY turn_key = '' DESC, start_ms DESC
        LIMIT {SUMMARY_LIMIT}
    """
    return list(await ch.query_all(sql, params={**params, "read_ops": list(READ_OPS)}))


def _model_scan_sql(
    where: str, *, dims: Sequence[str], include_cache: bool, include_marked: bool
) -> str:
    """The summary grouped by `dims`, `model` among them, one row per model an op called
    (`MODEL_ENTRY_SQL`): `cost_usd`, `tokens` and `embed_tokens` are that model's own;
    `ops`, `errors` and latency are of the ops that called it, so an op of two models
    counts in both rows; `unpriced_ops` are the ops whose calls of that model had no price.
    `primary_ops`, `primary_errors` and `primary_unpriced_ops` count each op once, under
    its first entry, the costliest; `response_tokens` and the cache columns count each
    op's there too."""
    inner_dims = select_dims([d for d in dims if d != "model"])
    outer_dims = ", ".join("tupleElement(e, 'model') AS model" if d == "model" else d for d in dims)
    selected = (
        f"{outer_dims}, "
        "sum(tupleElement(e, 'cost')) AS cost_usd, "
        "sumIf(tupleElement(e, 'input') + tupleElement(e, 'cache_read') "
        "+ tupleElement(e, 'cache_write') + tupleElement(e, 'output'), "
        "tupleElement(e, 'kind') = 'llm') AS tokens, "
        "sumIf(tupleElement(e, 'input'), tupleElement(e, 'kind') = 'embedding') "
        "+ sumIf(toUInt64(embedding_tokens), legacy) AS embed_tokens, "
        "count() AS ops, "
        "countIf(mirror_marked = 0 AND success = false) AS errors, "
        "quantilesIf(0.5, 0.95, 0.99)(latency_ms, mirror_marked = 0) AS lat_q, "
        "countIf(tupleElement(e, 'unpriced') > 0) AS unpriced_ops, "
        "countIf(idx = 1) AS primary_ops, "
        "countIf(idx = 1 AND mirror_marked = 0 AND success = false) AS primary_errors, "
        "sumIf(toUInt64(response_tokens), idx = 1) AS response_tokens, "
        "countIf(idx = 1 AND unpriced_calls > 0) AS primary_unpriced_ops"
        + (", " + _cache_select("mirror_marked = 0 AND idx = 1") if include_cache else "")
    )
    return f"""
        SELECT {selected}
        FROM (
            SELECT {inner_dims + ", " if inner_dims else ""}latency_ms, success, mirror_marked,
                   embedding_tokens, response_tokens, unpriced_calls,
                   empty(cost_by_model) AS legacy,
                   {MODEL_ENTRY_SQL} AS entries{", args" if include_cache else ""}
            FROM {scan_source(dims)}
            WHERE org = {{org:String}}
              AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
              {"" if include_marked else "AND mirror_marked = 0"}
              {where}
        )
        ARRAY JOIN entries AS e, arrayEnumerate(entries) AS idx
        GROUP BY {", ".join(dims)}
        HAVING ops > 0
        ORDER BY ops DESC
        LIMIT {SUMMARY_LIMIT}
    """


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
    unpriced_marked: bool,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """The rollup's rows UNION ALL the events it has not folded, in one
    statement. Its rollup branch reads the rows and the window months'
    sentinels in one scan, so the marks it returns describe exactly the rollup
    rows it read; the tail takes the marks read just before as parameters. When
    the two agree every event is counted once; when a refresh landed between
    them the statement runs again."""
    sql = _rollup_summary_sql(
        where, dims=dims, include_marked=include_marked, unpriced_marked=unpriced_marked
    )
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


def _rollup_summary_sql(
    where: str, *, dims: Sequence[str], include_marked: bool, unpriced_marked: bool
) -> str:
    dims_sql = ", ".join(dims)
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
        "quantilesMerge(0.5, 0.95, 0.99)(latency_quantile_state) AS lat_q, "
        "sum(unpriced) AS unpriced_ops"
    )
    # A sentinel groups apart from the data (`is_mark`, and its month), sorts
    # first and is kept whatever its counts, so neither HAVING nor LIMIT drops
    # it; LIMIT adds room for the two window months' sentinels. The roll-up keeps
    # no unpriced count: a third leg counts it (`_unpriced_leg`), so each row
    # carries its own and the same LIMIT bounds both.
    group_by = ", ".join([*dims, "is_mark", "mark_month"])
    return f"""
        SELECT {dims_sql + (", " if dims_sql else "")}{base_select},
               org = '' AS is_mark,
               if(org = '', day, toDate(0)) AS mark_month,
               max(ingested_hwm) AS mark,
               max(ts_hwm) AS mark_since
        FROM (
            SELECT {ROLLUP_DIMS}, {ROLLUP_STATES}, ingested_hwm, ts_hwm, toUInt64(0) AS unpriced
            FROM loom.agent_cost_rollup_daily
            WHERE (org = {{org:String}} AND day BETWEEN {{from_d:Date}} AND {{to_d:Date}} {where})
               OR ({_SENTINEL} AND day BETWEEN {{last_month:Date}} AND {{this_month:Date}})
            UNION ALL
            SELECT org, namespace, agent, toDate(ts) AS day, operation, {TAIL_STATES},
                   toDateTime64(0, 3) AS ingested_hwm, toDateTime64(0, 3) AS ts_hwm,
                   toUInt64(0) AS unpriced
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
            UNION ALL
            {_unpriced_leg(where, dims=dims, unpriced_marked=unpriced_marked)}
        )
        GROUP BY {group_by}
        HAVING ops > 0 OR is_mark
        ORDER BY is_mark DESC, ops DESC
        LIMIT {SUMMARY_LIMIT + 2}
    """


def _unpriced_leg(where: str, *, dims: Sequence[str], unpriced_marked: bool) -> str:
    """The roll-up statement's third leg: the window's ops that called a model with no
    price (`unpriced_calls_idx` skips the granules without one), with no state. It groups
    by the caller's `dims` alone, cheaper than the whole grain where most ops are
    unpriced; each other key of the grain is a constant, set outside the filter, where its
    alias would shadow the column the filter reads."""
    keys = ", ".join(d if d in dims else f"{unset} AS {d}" for d, unset in _UNGROUPED.items())
    inner_dims = select_dims(dims)
    return f"""
        SELECT org, {keys}, {_NO_STATES},
               toDateTime64(0, 3) AS ingested_hwm, toDateTime64(0, 3) AS ts_hwm, unpriced
        FROM (
            SELECT org, {inner_dims + ", " if inner_dims else ""}count() AS unpriced
            FROM {ALL_EVENTS}
            WHERE org = {{org:String}}
              AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
              AND {_unpriced(unpriced_marked)}
              {where}
            GROUP BY {", ".join(["org", *dims])}
        )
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


# The org-wide budget's window, the last 24 hours; a cap's is `budget.spend_sql`'s.
_DAY_WINDOW: Final = "ts > now() - INTERVAL 1 DAY"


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
          AND {_DAY_WINDOW}
          {scope_where}
        """,
        params={"org": org, **scope_params},
    )
    return float((row or {}).get("spent") or 0.0), int((row or {}).get("ns_count") or 0)


async def namespace_unpriced_ops_24h(
    org: str, namespace: str, user_id: str, *, include_marked: bool, ch: _CHClient | None = None
) -> int:
    """The ops that called a model with no price in the spend a cap reads: the namespace's,
    or its `user_id`'s when one is named, over the current hour and the 24 before it, as
    `budget.spend_sql` reads. Marked ops count only with `include_marked`."""
    where = " AND namespace = {ns:String}"
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if user_id:
        where += " AND user_id = {uid:String}"
        params["uid"] = user_id
    return await _unpriced_ops(
        f"ts >= {SPEND_SINCE_SQL}", where, params, include_marked=include_marked, ch=ch
    )


async def org_unpriced_ops_24h(
    org: str,
    scope_where: str,
    scope_params: dict[str, Any],
    *,
    include_marked: bool,
    ch: _CHClient | None = None,
) -> int:
    """The ops that called a model with no price over the caller's scope of the org in the
    last 24 hours, as `org_spend_24h` reads. Marked ops count only with `include_marked`."""
    return await _unpriced_ops(
        _DAY_WINDOW,
        scope_where,
        {"org": org, **scope_params},
        include_marked=include_marked,
        ch=ch,
    )


async def _unpriced_ops(
    window: str,
    where: str,
    params: dict[str, Any],
    *,
    include_marked: bool,
    ch: _CHClient | None,
) -> int:
    ch = ch or _default_client()
    row = await ch.query_one(
        f"""
        SELECT count() AS unpriced_ops
        FROM {ALL_EVENTS}
        WHERE org = {{org:String}} AND {window} AND {_unpriced(include_marked)}
          {where}
        """,
        params=params,
    )
    return int((row or {}).get("unpriced_ops") or 0)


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
    """The turn ledger grouped by `dims` (FINAL), at most 5000 rows by cost; grouped by
    `prompt_id`, a row names its prompt as `turn_prompt`."""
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
    dims_sql = ", ".join(_AGENT_DIM_SQL.get(d, d) for d in dims)
    group_by = ", ".join(_AGENT_DIM_GROUP.get(d, d) for d in dims)
    sql = f"""
        SELECT {dims_sql + (", " if dims_sql else "")}
               count()                                   AS turns,
               uniqExact(session_id)                     AS sessions,
               sum(toUInt64(input_tokens))               AS input_tokens,
               sum(toUInt64(cache_read_tokens))          AS cache_read_tokens,
               sum(toUInt64(cache_creation_5m_tokens) + toUInt64(cache_creation_1h_tokens))
                                                         AS cache_write_tokens,
               sum(toUInt64(output_tokens))              AS output_tokens,
               sum(toUInt64(reasoning_tokens))           AS reasoning_tokens,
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
