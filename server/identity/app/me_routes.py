"""The caller API: `/v1/me/*`, the JSON endpoints about the authenticated
caller that the dashboard calls. Per-user state and the sharing summary here,
the caller's own tokens in `me_service_accounts.py`. `attach` mounts all of it;
the dashboard page itself is `dashboard_routes.py`.

These endpoints authenticate through `me_callers`, not the operation
registry's role gate.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from server.core import pg, pg_registry
from server.core.datetimes import naive_utc_now_seconds
from server.core.grant_sql import LIVE_GRANT
from server.core.naming import WILDCARD_REFUSED, fits_rule, sent_name_refusal
from server.identity.app import me_callers, me_service_accounts
from server.identity.app.namespace_autoregister import NewNameRefused, refuse_new_name
from server.memory.app import served_reads
from server.observability.store.event_reads import MASKED_EVENTS
from server.settings import settings

me_router = APIRouter()


@me_router.post("/v1/me/set-default-namespace")
async def me_set_default_namespace(
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    """Persist the caller's currently-selected workspace.

    The MCP transport reads `loom.user_state` to resolve the caller's
    default workspace, so the dashboard's selection becomes the default for MCP
    clients too — single source of truth across surfaces. Three names are refused, in
    this order: one past the bound a call may send (`sent_name_refusal`), before
    anything is read of it; the name `*`; and a new name of another alphabet than the
    rule's, as a first write into it is (`namespace_autoregister.refuse_new_name`).
    Any other name is stored as given: the read (`caller_home._gate_view`) counts it
    only where the token making the call reaches it by its claims and the caller's
    grants, never by platform reach, which also covers a grant revoked later.
    """
    import time as _time

    from server.core.ch import get_client

    subject, org = await me_callers.caller_identity(request)

    namespace = str(payload.get("namespace") or "").strip()
    if not namespace:
        raise HTTPException(
            status_code=422,
            detail={"code": "VALIDATION_FAILED", "message": "namespace required"},
        )
    if reason := sent_name_refusal("namespace", namespace):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_FAILED",
                "message": f"`namespace`: {reason}",
                "field": "namespace",
            },
        )
    if namespace == "*":
        raise HTTPException(
            status_code=422, detail={"code": "VALIDATION_FAILED", "message": WILDCARD_REFUSED}
        )
    try:
        await _refuse_new_name(request, org, namespace)
    except NewNameRefused as e:  # a name no first write could start
        raise HTTPException(status_code=422, detail={"code": e.code, "message": e.message}) from e

    now = naive_utc_now_seconds()
    # The row carries every column anything reads. `extraction_paused` is left to its
    # default: the column stays in the table (migrations only add), and nothing reads it.
    # Committed, not batched: the table is partitioned by org, so a shared flush still
    # makes a part per org, and a flush that spans more than 100 orgs fails for every
    # insert in it.
    await get_client().insert(
        "loom.user_state",
        [
            {
                "org": org,
                "subject": subject,
                "default_namespace": namespace,
                "updated_at": now,
                "version": _time.time_ns(),
            }
        ],
    )
    return {"subject": subject, "org": org, "default_namespace": namespace}


async def _refuse_new_name(request: Request, org: str, namespace: str) -> None:
    """Raise NewNameRefused for a name of another alphabet than the rule's that is not in
    use (`refuse_new_name`), and for one the bearer does not reach by its claims and grants
    (`caller_home.reaches`) before anything is read of it, so the answer does not tell such
    a token whether the name is in use."""
    from server.auth.bearer import verify_bearer_header
    from server.core.ch import get_client
    from server.identity.app.caller_home import reaches

    if fits_rule(namespace):
        return
    auth = await verify_bearer_header(
        request.headers.get("Authorization"), fallback_org=settings.self_signup_org
    )
    if auth is not None and not await reaches(auth, org, namespace):
        raise NewNameRefused()
    await refuse_new_name(org, namespace, ch=get_client())


@me_router.get("/v1/me/default-namespace")
async def me_default_namespace(request: Request) -> dict[str, object]:
    """Where a call from the bearer's token that names no namespace lands, in `org`, the
    caller's (`caller_org`: the token's own, or for a `*` or org-less token the request
    host's org, else the sign-up org): the namespace MCP fills into such a call
    (`caller_home.default_and_readable`, none in an org this cell does not answer for:
    `caller_home.answers_here`), never `*`. `namespace` is "" when the token has none
    there; `readable` then lists the namespaces it names and may read, one of which such a
    call names instead. The CLI asks this before a command that names no namespace."""
    from server.auth.context import caller_org
    from server.identity.app.caller_home import answers_here, default_and_readable

    info = await me_callers.require_authed_info(request)
    org = caller_org(info) or ""
    here = bool(org) and await answers_here(info, org)
    namespace, readable = await default_and_readable(info, org) if here else ("", [])
    return {"org": org, "namespace": namespace, "readable": readable}


_SHARING_WRITE_OPS = [
    "memory.set",
    "memory.append_batch",
    "memory.bulk_set",
    "memory.update_by_id",
    "memory.pin",
    "memory.promote",
    # The ways agents actually populate a namespace. The hook plugins write almost only
    # through observe.record; a seeded namespace arrives through set_from_messages or
    # memory.import; typed records and knowledge are writes too. Without them every
    # producer would show "0 writes".
    "memory.import",
    "memory.set_from_messages",
    "memory.record.write",
    "knowledge.add",
    "observe.record",
]
# A recall is any read that pulled stored knowledge into an agent's context:
# memory.search on a memory namespace, or a code read on a repository index
# (repositories are read-only, so reads are the only activity they can ever show; counting
# memory.search alone would show every repository as "0 recalls"). Status pokes are not
# recalls.
_SHARING_RECALL_OPS = [
    "memory.search",
    "code.search",
    "code.grep",
    "code.symbol",
    "code.ask",
    "code.context_pack",
    "code.impact",
    "code.blame_range",
    "code.callers",
    "code.callees",
    "code.trace",
    "code.history",
    "code.review_brief",
    "code.bisect_candidates",
    "code.setting_facts",
    "code.verify_citations",
    "code.examples",
    "code.conventions",
]
# The recorded `namespace_scope` values of a search that read more than the namespace it
# was addressed to. An event records the scope as the caller sent it.
_CROSS_NAMESPACE_SCOPES = ("all_mine", "taken_up")


def _sharing_agent_statement(grant_subq: str) -> str:
    """Each agent's activity in each namespace `grant_subq` selects, over seven days:
    its writes and recalls, and the size of the context packs it received there.

    A `context.pack` row is neither a write nor a recall, and `HAVING` keeps only the
    agents with one of those, so the pack rows add figures to a row and never a row.
    The size is read from the pack rows that recorded one (`out_pack_tokens`): a row
    without the key is left out of the median, not counted as zero, and `pack_rows`
    says how many held it. The two maxima are the largest size the sections served from
    taken-up namespaces had, read from the row's `name=tokens` map."""
    return f"""
        WITH extractKeyValuePairs(args['out_pack_sections'], '=', ',') AS pack_sections
        SELECT agent, namespace,
               countIf(operation IN {{wops:Array(String)}}) AS writes,
               countIf(operation IN {{rops:Array(String)}}) AS recalls,
               countIf(operation IN {{rops:Array(String)}}
                       AND args['namespace_scope'] IN {{cross:Array(String)}}) AS cross_ns,
               countIf(operation = 'context.pack'
                       AND mapContains(args, 'out_pack_tokens')) AS pack_rows,
               quantileIf(0.5)(toUInt32OrZero(args['out_pack_tokens']),
                   operation = 'context.pack'
                   AND mapContains(args, 'out_pack_tokens')) AS pack_tokens_p50,
               maxIf(toUInt32OrZero(pack_sections['other_namespaces']),
                   operation = 'context.pack') AS other_namespaces_tokens_max,
               maxIf(toUInt32OrZero(pack_sections['taken_up_memories']),
                   operation = 'context.pack') AS taken_up_memories_tokens_max
        FROM {MASKED_EVENTS}
        WHERE org = {{org:String}}
          AND namespace IN ({grant_subq})
          AND ts > now() - INTERVAL 7 DAY
          AND (operation IN {{wops:Array(String)}} OR operation IN {{rops:Array(String)}}
               OR operation = 'context.pack')
          AND success = true
          AND agent != ''
        GROUP BY agent, namespace
        HAVING writes + recalls > 0
        ORDER BY writes + recalls DESC
        """


def _fold_sharing_agent_rows(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """One row per agent × namespace, and the same summed per agent.

    A cross-namespace recall is a read whose recorded `namespace_scope` is one of
    `_CROSS_NAMESPACE_SCOPES`: it read the caller's own namespaces (the all_mine fan-out)
    or the ones the caller took up, not only the one it was addressed to. Rows logged
    without the argument are not claimed as cross-namespace; code
    reads never are, a repository is one namespace.

    The pack figures stay on the namespace rows (a median is not summed across
    namespaces), each None when no pack row of that agent and namespace recorded a size.
    """
    per_ns: list[dict[str, Any]] = []
    by_agent: dict[str, dict[str, int]] = {}
    for r in rows:
        agent = str(r["agent"])
        writes, recalls, cross = int(r["writes"]), int(r["recalls"]), int(r["cross_ns"])
        sized = int(r["pack_rows"]) > 0
        per_ns.append(
            {
                "agent": agent,
                "namespace": str(r["namespace"]),
                "writes": writes,
                "recalls": recalls,
                "cross_namespace_recalls": cross,
                "pack_tokens_p50": round(float(r["pack_tokens_p50"])) if sized else None,
                "other_namespaces_tokens_max": (
                    int(r["other_namespaces_tokens_max"]) if sized else None
                ),
                "taken_up_memories_tokens_max": (
                    int(r["taken_up_memories_tokens_max"]) if sized else None
                ),
            }
        )
        acc = by_agent.setdefault(agent, {"writes": 0, "recalls": 0, "cross": 0})
        acc["writes"] += writes
        acc["recalls"] += recalls
        acc["cross"] += cross
    agents = [
        {
            "agent": a,
            "writes": v["writes"],
            "recalls": v["recalls"],
            "cross_namespace_recalls": v["cross"],
        }
        for a, v in sorted(by_agent.items(), key=lambda kv: -(kv[1]["writes"] + kv[1]["recalls"]))
    ]
    return agents, per_ns


def _with_served(rows: list[dict[str, Any]], served: dict[str, int] | None) -> list[dict[str, Any]]:
    """Each namespace row with its `served_7d`: the namespace's sum, 0 for a namespace
    that served nothing, and None on every row when the read failed (`served` is None)."""
    return [
        {**row, "served_7d": None if served is None else served.get(row["namespace"], 0)}
        for row in rows
    ]


_PG_MY_GRANTS = f"""
    SELECT namespace, role, granted_at FROM loom.namespace_grants
    WHERE org = $1 AND lower(subject) = ANY($2) AND {LIVE_GRANT}
    ORDER BY granted_at DESC
"""


@me_router.get("/v1/me/sharing-summary")
async def me_sharing_summary(request: Request) -> dict[str, object]:
    """Aggregate multi-namespace memory sharing into one dashboard payload.

    Four datasets, all scoped to namespaces the caller has an active
    grant on (loom.namespace_grants), the single user "you" with auth off:
      1. Per-agent activity (writes / recalls) in the last 7 days, per
         namespace and summed, with the size of the agent's context packs
         on each namespace row.
      2. Per-namespace membership + member counts.
      3. Per-namespace activity (writes / recalls) over the same window.
      4. Per-namespace memories served to agents over the same window.
    """
    from server.core.ch import get_client

    # Auth-off keeps a self-minted bearer's subject so per-subject role lookups
    # stay accurate on multi-member namespaces.
    subject, org = await me_callers.caller_identity(request)
    subs = await me_callers.lowered_aliases(org, subject)

    ch = get_client()
    params: dict[str, Any] = {"org": org, "subs": subs}
    if pg.enabled():
        # The grants live in Postgres: the activity reads below take their namespaces bound.
        my_grants = await pg.fetch_rows(_PG_MY_GRANTS, org, subs)
        params["mine"] = sorted({str(r["namespace"]) for r in my_grants})
        grant_subq = "SELECT arrayJoin({mine:Array(String)})"
    else:
        grant_subq = """
        SELECT namespace FROM loom.namespace_grants FINAL
        WHERE org = {org:String}
          AND lower(subject) IN {subs:Array(String)}
          AND {live}
    """.replace("{live}", LIVE_GRANT)

    # 1. Per-agent activity (writes + recalls) within my namespaces, per
    #    namespace (the Flow page filters to the namespace it shows) and summed per agent.
    write_ops = _SHARING_WRITE_OPS
    recall_ops = _SHARING_RECALL_OPS
    agent_rows = await ch.query_all(
        _sharing_agent_statement(grant_subq),
        params={
            **params,
            "wops": write_ops,
            "rops": recall_ops,
            "cross": list(_CROSS_NAMESPACE_SCOPES),
        },
    )
    agents_payload, agent_namespaces_payload = _fold_sharing_agent_rows(agent_rows)

    # 2. Namespace membership + member counts. Combined in Python rather
    #    than a cross-FINAL SQL JOIN; the dataset is tens of rows per user.
    if not pg.enabled():
        my_grants_sql = """
        SELECT namespace, role, granted_at
        FROM loom.namespace_grants FINAL
        WHERE org = {org:String}
          AND lower(subject) IN {subs:Array(String)}
          AND {live}
        ORDER BY granted_at DESC
        """.replace("{live}", LIVE_GRANT)
        my_grants = await ch.query_all(
            my_grants_sql,
            params={"org": org, "subs": subs},
        )
    my_ns_set = [r["namespace"] for r in my_grants]

    member_counts: dict[str, int] = {}
    visibilities: dict[str, str] = {}
    if my_ns_set:
        if pg.enabled():
            member_rows = await pg.fetch_rows(
                "SELECT namespace, count(DISTINCT subject) AS members FROM loom.namespace_grants"
                f" WHERE org = $1 AND namespace = ANY($2) AND {LIVE_GRANT} GROUP BY namespace",
                org,
                my_ns_set,
            )
        else:
            member_rows = await ch.query_all(
                """
            SELECT namespace, uniqExact(subject) AS members
            FROM loom.namespace_grants FINAL
            WHERE org = {org:String}
              AND namespace IN {ns:Array(String)}
              AND {live}
            GROUP BY namespace
            """.replace("{live}", LIVE_GRANT),
                params={"org": org, "ns": my_ns_set},
            )
        member_counts = {r["namespace"]: int(r["members"]) for r in member_rows}

        if pg.enabled():
            vis_rows = await pg_registry.select(
                ("namespace", "visibility"),
                "org = $1 AND namespace = ANY($2::text[])",
                org,
                my_ns_set,
            )
        else:
            vis_rows = await ch.query_all(
                """
                SELECT namespace, toString(visibility) AS visibility
                FROM loom.namespaces FINAL
                WHERE org = {org:String}
                  AND namespace IN {ns:Array(String)}
                """,
                params={"org": org, "ns": my_ns_set},
            )
        visibilities = {r["namespace"]: r["visibility"] for r in vis_rows}

        # 3. Per-namespace activity (writes + recalls last 7d).
        ns_activity_rows = await ch.query_all(
            (
                """
            SELECT
                namespace,
                sum(if(operation IN {wops:Array(String)}, 1, 0)) AS writes,
                sum(if(operation IN {rops:Array(String)}, 1, 0)) AS recalls
            FROM {masked_events}
            WHERE org = {org:String}
              AND namespace IN {ns:Array(String)}
              AND ts > now() - INTERVAL 7 DAY
              AND success = true
            GROUP BY namespace
            """
            ).replace("{masked_events}", MASKED_EVENTS),
            params={"org": org, "ns": my_ns_set, "wops": write_ops, "rops": recall_ops},
        )
        ns_activity = {r["namespace"]: r for r in ns_activity_rows}
    else:
        ns_activity = {}

    namespace_rows = [
        {
            "namespace": r["namespace"],
            "role": r["role"],
            "visibility": visibilities.get(r["namespace"], "private"),
            "member_count": member_counts.get(r["namespace"], 1),
            "writes_7d": int((ns_activity.get(r["namespace"]) or {}).get("writes") or 0),
            "recalls_7d": int((ns_activity.get(r["namespace"]) or {}).get("recalls") or 0),
        }
        for r in my_grants
    ]
    # 4. Memories each of those namespaces served to agents, in one grouped read.
    namespaces_payload = _with_served(
        namespace_rows, await served_reads.served_7d_by_namespace(org, my_ns_set)
    )
    # Exclude sentinel agents (`*` SPA wildcard, `-` no-agent default) from
    # the cross-ns total so it reflects MCP/SDK activity, not dashboard browsing.
    real_agents = [a for a in agents_payload if a["agent"] not in ("*", "-")]
    total_writes = sum(p["writes_7d"] for p in namespaces_payload)
    total_recalls = sum(p["recalls_7d"] for p in namespaces_payload)
    total_cross = sum(p["cross_namespace_recalls"] for p in real_agents)

    return {
        "subject": subject,
        "org": org,
        "window_days": 7,
        "totals": {
            "writes": total_writes,
            "recalls": total_recalls,
            "cross_namespace_recalls": total_cross,
            "namespaces": len(namespaces_payload),
            "agents": len(agents_payload),
        },
        "agents": agents_payload,
        "agent_namespaces": agent_namespaces_payload,
        "namespaces": namespaces_payload,
    }


@me_router.get("/v1/me/aliases")
async def me_aliases(request: Request) -> dict[str, object]:
    """The caller's own email aliases, pending and verified, for the dashboard's Settings →
    Connected accounts, where the person confirms a pending one: a person's own sign-in
    session only. A bot, a service token, a token a person minted and a delegated or
    acting-for call get an empty list."""
    from server.auth import alias_proof, alias_rows
    from server.identity.app.person_aliases import entry

    info = await me_callers.require_authed_info(request)
    subject = alias_proof.person_of(info)
    if not subject:
        return {"aliases": []}
    rows = await alias_rows.own(info.org, await me_callers.lowered_aliases(info.org, subject))
    return {"aliases": [entry(r).model_dump(mode="json") for r in rows]}


def attach(app: Any) -> None:
    """Mount the caller API on the FastAPI app. Both routers declare whole
    paths and are included with no prefix: the ledger row and the query tag of
    a route are named from the path its router declares."""
    tagged = [Depends(me_callers.tag_route)]
    app.include_router(me_router, dependencies=tagged)
    app.include_router(me_service_accounts.router, dependencies=tagged)


__all__ = ["attach", "me_router"]
