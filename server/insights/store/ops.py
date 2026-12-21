"""The ops plane's statements: the deployment self-checks' reads of
`system.parts` / `system.part_log`, the parts an out-of-band build has not
reached yet, the pending embedding stubs, the op mix over `agent_events`, and
ops.incidents' ClickHouse ping."""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.core.schema import build_check
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.observability.store.event_reads import MASKED_EVENTS

# not a setting: the op whose own polls a request share must not count, since a client
# polling it through an outage would dilute the failures it asks about
INCIDENTS_OP = "ops.incidents"


async def ping(*, ch: _CHClient | None = None) -> bool:
    """Whether ClickHouse answers `SELECT 1`."""
    ch = ch or _default_client()
    row = await ch.query_one("SELECT 1 AS one")
    return bool(row and row.get("one") == 1)


async def active_parts_by_table(*, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The 20 loom tables with the most active parts, with their row counts."""
    ch = ch or _default_client()
    return list(
        await ch.query_all(
            """
            SELECT table, count() AS parts, sum(rows) AS rows
            FROM system.parts
            WHERE active AND database = currentDatabase()
            GROUP BY table
            ORDER BY parts DESC
            LIMIT 20
            """
        )
    )


async def failed_merges_15m(*, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """Per loom table, the merges that failed in the last quarter hour. Raises
    where `system.part_log` does not exist yet (replica-local, created on its
    first flush)."""
    ch = ch or _default_client()
    return list(
        await ch.query_all(
            """
                SELECT table, count() AS failures, any(error) AS error_code,
                       any(merge_reason) AS merge_reason, max(event_time) AS last_failure
                FROM system.part_log
                WHERE database = currentDatabase() AND event_type = 'MergeParts' AND error != 0
                  AND event_time > now() - INTERVAL 15 MINUTE
                GROUP BY table
                ORDER BY failures DESC
                LIMIT 10
                """
        )
    )


async def embedding_stub_count(
    org: str, namespace: str | None = None, *, ch: _CHClient | None = None
) -> int:
    """Live memory embedding rows still waiting for their vector (`embedding_dim = 0`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    ns_filter = ""
    if namespace:
        ns_filter = "AND namespace = {ns:String}"
        params["ns"] = namespace
    row = await ch.query_one(
        f"""
            SELECT count() AS n
            FROM loom.memory_embeddings FINAL
            WHERE org = {{org:String}}
              {ns_filter}
              AND embedding_dim = 0
              AND tombstoned_at IS NULL
            """,
        params=params,
    )
    return int(row["n"]) if row else 0


async def memory_op_counts(
    org: str, namespace: str | None, window_days: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Successful memory-plane operations per name over the window (at most 200),
    each with up to 50 of the agents that called it. The inspectors' calls
    (`INSPECTOR_CONSUMERS`: the dashboard, Ask AI, the command line's inspection commands)
    look at memory on a person's behalf and are not an agent's use of it."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "days": int(window_days),
        "inspectors": list(INSPECTOR_CONSUMERS),
    }
    ns_filter = ""
    if namespace:
        ns_filter = "AND namespace = {ns:String}"
        params["ns"] = namespace
    return list(
        await ch.query_all(
            f"""
        SELECT operation, count() AS c, groupUniqArray(50)(agent) AS agents
        FROM {MASKED_EVENTS}
        WHERE org = {{org:String}}
          {ns_filter}
          AND ts > now() - INTERVAL {{days:UInt16}} DAY
          AND success
          AND consumer NOT IN {{inspectors:Array(String)}}
          AND (operation LIKE 'memory.%' OR operation LIKE 'working_memory.%'
               OR operation LIKE 'context.%' OR operation LIKE 'facts.%')
        GROUP BY operation
        ORDER BY c DESC
        LIMIT 200
        """,
            params=params,
        )
    )


async def request_errors_by_class(
    org: str, minutes: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The org's requests (`calls`) and server-side failures (`failed`) per SLO class
    over the last `minutes`, from the SLI rollup (`slo_class != ''` leaves out its resume
    marks), not counting `ops.incidents`' own polls. The rollup trails the ledger by one
    to two minutes."""
    ch = ch or _default_client()
    return list(
        await ch.query_all(
            """
            SELECT slo_class, sum(requests) AS calls, sum(server_errors) AS failed
            FROM loom_telemetry.sli_minute
            WHERE slo_class != ''
              AND minute >= toStartOfMinute(now() - toIntervalMinute({minutes:UInt32}))
              AND org = {org:String}
              AND operation != {polls:String}
            GROUP BY slo_class
            ORDER BY slo_class
            LIMIT 16
            """,
            params={"org": org, "minutes": int(minutes), "polls": INCIDENTS_OP},
        )
    )


async def request_objectives(
    org: str, minutes: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`request_errors_by_class`'s counts and the objectives' in one statement, which the
    ClickHouse-only mode runs in its place: per SLO class, `calls` and `failed` over the
    last `minutes`, and over the last 5 and 30 minutes, hour and 6 hours the requests,
    server-side failures, ok calls and slow calls (`calls_5m`, `failed_5m`, `ok_5m`,
    `slow_5m`, ...). The rollup's sort key puts `org` last, so the read scans every org's
    rows of the 6 hours, which a ClickHouse-only deployment's traffic keeps small. No
    alias is a column's name, which would shadow the column in the other sums."""
    ch = ch or _default_client()
    return list(
        await ch.query_all(
            """
            WITH toStartOfMinute(now() - toIntervalMinute({minutes:UInt32})) AS since,
                 toStartOfMinute(now() - toIntervalMinute(5)) AS m5,
                 toStartOfMinute(now() - toIntervalMinute(30)) AS m30,
                 toStartOfMinute(now() - toIntervalHour(1)) AS h1,
                 toStartOfMinute(now() - toIntervalHour(6)) AS h6
            SELECT slo_class,
                   sumIf(requests, minute >= since) AS calls,
                   sumIf(server_errors, minute >= since) AS failed,
                   sumIf(requests, minute >= m5) AS calls_5m,
                   sumIf(server_errors, minute >= m5) AS failed_5m,
                   sumIf(requests - server_errors - client_errors, minute >= m5) AS ok_5m,
                   sumIf(slow, minute >= m5) AS slow_5m,
                   sumIf(requests, minute >= m30) AS calls_30m,
                   sumIf(server_errors, minute >= m30) AS failed_30m,
                   sumIf(requests - server_errors - client_errors, minute >= m30) AS ok_30m,
                   sumIf(slow, minute >= m30) AS slow_30m,
                   sumIf(requests, minute >= h1) AS calls_1h,
                   sumIf(server_errors, minute >= h1) AS failed_1h,
                   sumIf(requests - server_errors - client_errors, minute >= h1) AS ok_1h,
                   sumIf(slow, minute >= h1) AS slow_1h,
                   sumIf(requests, minute >= h6) AS calls_6h,
                   sumIf(server_errors, minute >= h6) AS failed_6h,
                   sumIf(requests - server_errors - client_errors, minute >= h6) AS ok_6h,
                   sumIf(slow, minute >= h6) AS slow_6h
            FROM loom_telemetry.sli_minute
            WHERE slo_class != ''
              AND minute >= least(since, h6)
              AND org = {org:String}
              AND operation != {polls:String}
            GROUP BY slo_class
            ORDER BY slo_class
            LIMIT 16
            """,
            params={"org": org, "minutes": int(minutes), "polls": INCIDENTS_OP},
        )
    )


async def parts_lacking(
    table: str, indexes: dict[str, str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """index name -> active parts of loom.<table> that do not store it, for
    each text index in `indexes` (name -> its expression), from the probe
    `server.core.schema.build_check` describes."""
    ch = ch or _default_client()
    out: dict[str, int] = {}
    for name, expr in indexes.items():
        plan = await ch.query_all(
            build_check.index_probe_sql(f"loom.{table}", expr, in_partition=False)
        )
        explain = "\n".join(str(v) for r in plan for v in r.values())
        out[name] = build_check.parts_lacking_index(explain, name) if explain else 0
    return out
