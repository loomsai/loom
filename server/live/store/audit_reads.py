"""The reads of live legs' audit rows: their outcomes over the last day and the last
breaker transition of each process."""

from __future__ import annotations

from typing import Any

from server.core.ch import get_client, query_tag

# not a setting: a memory bound on one org's registrations
_ROWS_MAX = 100_000

_OUTCOMES = """
SELECT namespace,
       JSONExtractString(subject, 'source_id') AS source_id,
       any(JSONExtractString(subject, 'source_name')) AS source_name,
       any(JSONExtractString(subject, 'engine')) AS engine,
       if(JSONExtractString(subject, 'reason') = '',
          JSONExtractString(subject, 'state'),
          concat(JSONExtractString(subject, 'state'), ':',
                 JSONExtractString(subject, 'reason'))) AS outcome,
       count() AS n
FROM loom.audit_log
WHERE org = {{org:String}}{scope}
  AND event_type = 'live.leg'
  AND ts >= now64(3) - INTERVAL 1 DAY
  AND JSONExtractString(subject, 'source_id') != ''
  AND NOT JSONExtractBool(subject, 'private')
GROUP BY namespace, source_id, outcome
LIMIT {{limit:UInt32}}
"""

_HEADS = """
SELECT namespace,
       JSONExtractString(subject, 'source_id') AS source_id,
       argMax(JSONExtractString(subject, 'source_name'), ts) AS source_name,
       argMax(JSONExtractString(subject, 'engine'), ts) AS engine,
       instance,
       argMax(JSONExtractString(subject, 'to'), ts) AS state,
       max(ts) AS at
FROM loom.audit_log
WHERE org = {{org:String}}{scope}
  AND event_type = 'live.breaker'
  AND ts >= now64(3) - INTERVAL 7 DAY
GROUP BY namespace, source_id, instance
LIMIT {{limit:UInt32}}
"""


def _statement(template: str, namespaces: list[str] | None) -> str:
    scope = "\n  AND namespace IN {namespaces:Array(String)}" if namespaces is not None else ""
    return template.format(scope=scope)


def _params(org: str, namespaces: list[str] | None) -> dict[str, Any]:
    params: dict[str, Any] = {"org": org, "limit": _ROWS_MAX}
    if namespaces is not None:
        params["namespaces"] = namespaces
    return params


async def outcomes_24h(org: str, namespaces: list[str] | None) -> list[dict[str, Any]]:
    """Live legs per (namespace, registration, outcome) over the last day; `outcome` is
    `<state>` or `<state>:<reason>`. `namespaces` None reads every namespace of `org`. A
    row that names no registration, a leg on another org's, and a private leg's row,
    which holds no outcome, are left out."""
    with query_tag("live.leg_states"):
        rows = await get_client().query_all(
            _statement(_OUTCOMES, namespaces), params=_params(org, namespaces)
        )
    return [dict(r) for r in rows]


async def breaker_heads(org: str, namespaces: list[str] | None) -> list[dict[str, Any]]:
    """Each process's last breaker transition per (namespace, registration) over the
    last week: `state` is the state it moved to, `at` when."""
    with query_tag("live.leg_states"):
        rows = await get_client().query_all(
            _statement(_HEADS, namespaces), params=_params(org, namespaces)
        )
    return [dict(r) for r in rows]
