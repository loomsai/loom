"""The exposure ledger: which token saw which memories.

An agent's memory leakage can be measured as the number of distinct records an attacker
extracts across many prompts. The other logs cannot compute that after the fact:
`search_trace_log` is off by default and keyed on the client-asserted `agent`;
`memory_usage_events` records ids without a request; `agent_events` records a query
digest without ids. This module records one row per read call with the verified token
subject, the returned keys and a query digest — never the query text, which is what kept
the trace log off — so it can stay on by default, and a materialized view keeps that
metric (distinct keys per actor per hour) current.

The row joins the process's read batch (`read_batch`), which sends the rows of half a
second in one insert, never waited by the read: observability only, never read by
retrieval; a lost row is counted and logged. A read that a breadth rule counts writes its
row before the answer instead (`policy_witness.hold_exposure`). Gated by
`LOOM_MEMORY_EXPOSURE_LEDGER_ENABLED` (default on).
"""

from __future__ import annotations

import hashlib
from typing import Any

from server.core.ch_writes import encodable_row
from server.core.datetimes import naive_utc_now
from server.memory.app import read_batch
from server.memory.store import exposure_ledger as store

BREADTH_TABLE = "loom.memory_exposure_breadth_hourly"

_SENTINEL = "-"

# The largest UInt16, the type of top_k, returned_count and below_floor_count: a larger
# count fails the batch's insert and every row in it.
_COUNT_MAX = 65_535  # not a setting: the columns' type

# The table's rows in the process's read batch, which counts and logs those it loses.
EXPOSURES = read_batch.register(store.TABLE, store.insert)


def query_digest(text: str | None) -> str:
    """`sha256:<16 hex>/<chars>` — the agent_events.args shape.
    Same query, same digest, so an operator can correlate without reading it."""
    if not text:
        return ""
    h = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return f"sha256:{h}/{len(text)}"


def _ident(value: Any) -> str:
    v = str(value or "").strip()
    return v if v else _SENTINEL


def _capped(value: Any) -> int:
    return min(int(value or 0), _COUNT_MAX)


def build_row(
    *,
    operation: str,
    org: str,
    namespace: str,
    agent: str = "",
    user_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    read_scope: str = "namespace",
    query: str | None = None,
    top_k: int = 0,
    keys: list[str],
    below_floor: int = 0,
    auth: Any = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Pure builder for one ledger row; unit-tested without ClickHouse."""
    return encodable_row(
        {
            "ts": naive_utc_now(),
            "org": org,
            "namespace": namespace,
            "actor": str(getattr(auth, "subject", "") or "") if auth is not None else "",
            "token_id": str(getattr(auth, "token_id", "") or "") if auth is not None else "",
            # `-` for a read that names no agent and a named one as it stands: the label a
            # `breadth_within` leaf keyed by agent counts under (`compile_breadth`).
            "agent": str(agent or _SENTINEL),
            "user_id": _ident(user_id),
            "session_id": _ident(session_id),
            "run_id": _ident(run_id),
            "operation": operation,
            "request_id": str(request_id or ""),
            "read_scope": str(read_scope or "namespace"),
            "query_digest": query_digest(query),
            "top_k": _capped(top_k),
            "returned_keys": [str(k) for k in keys],
            "returned_count": _capped(len(keys)),
            "below_floor_count": _capped(below_floor),
        }
    )


def enabled() -> bool:
    from server.settings import settings

    return bool(settings.memory_exposure_ledger_enabled)


def record_exposure(
    *,
    operation: str,
    org: str,
    namespace: str,
    keys: list[str],
    agent: str = "",
    user_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    read_scope: str = "namespace",
    query: str | None = None,
    top_k: int = 0,
    below_floor: int = 0,
) -> dict[str, Any] | None:
    """Append one row for a read that returned `keys`. Returns the row it
    built (or None when the ledger is off or nothing was returned) so a
    caller can assert on it without a database."""
    if not enabled() or not keys:
        return None
    from server.auth.context import current_auth
    from server.core import request_work
    from server.core.logging_config import request_id_var
    from server.observability.run_context import ledger_run_for

    row = build_row(
        operation=operation,
        org=org,
        namespace=namespace,
        # The agent the transports' gate counts the call under, whatever agent the
        # handler hands the read it makes; the one handed where no gate judged a call.
        agent=request_work.exposed_agent() or agent,
        user_id=user_id,
        session_id=session_id,
        # The read's own run (a scope) when it carried one, else the run the transport
        # bound the request to — the join key the usage fold derives `acted` from.
        run_id=ledger_run_for(run_id),
        read_scope=read_scope,
        query=query,
        top_k=top_k,
        keys=keys,
        below_floor=below_floor,
        auth=current_auth(),
        request_id=request_id_var.get() or "",
    )

    from server.identity.app.policy_witness import hold_exposure

    def _queue() -> None:
        EXPOSURES.enqueue([row])

    # A breadth rule counts this row: written (a waited insert) before the answer instead.
    if not hold_exposure(row, _queue):
        _queue()
    return row


def keys_of(hits: list[Any]) -> tuple[list[str], int]:
    """(returned keys, below-floor count) from a hit list; computed rows
    (`source == "computed"`) carry no stored memory and are skipped."""
    keys: list[str] = []
    below = 0
    for h in hits:
        if getattr(h, "source", "") == "computed":
            continue
        k = getattr(h, "memory_key", "")
        if not k:
            continue
        keys.append(str(k))
        comps = getattr(h, "score_components", None)
        if isinstance(comps, dict) and comps.get("below_floor"):
            below += 1
    return keys, below


SUMMARY_SQL = f"""
SELECT
    actor,
    agent,
    uniqExactMerge(keys_state) AS distinct_keys,
    uniqExactMerge(calls_state) AS calls,
    min(hour) AS first_hour,
    max(hour) AS last_hour
FROM {BREADTH_TABLE}
WHERE org = {{org:String}} AND namespace = {{ns:String}}
  AND hour >= now() - toIntervalHour({{hours:UInt32}})
GROUP BY actor, agent
ORDER BY distinct_keys DESC
LIMIT {{lim:UInt32}}
"""


async def summarize(
    org: str, namespace: str, *, since_hours: int = 24, limit: int = 50
) -> tuple[list[dict[str, Any]], int]:
    """Per-(actor, agent) distinct keys and calls over the window, plus the
    namespace's live row count so the caller can report the fraction —
    distinct keys extracted over memory size."""
    import server.memory.store as memory_repo
    from server.core.ch import get_client

    ch = get_client()
    rows = await ch.query_all(
        SUMMARY_SQL,
        params={"org": org, "ns": namespace, "hours": int(since_hours), "lim": int(limit)},
    )
    return rows, await memory_repo.live_row_count(org, namespace, ch=ch)
