"""The Flow summary's per-agent read over real event rows: the `context.pack` rows it
reads add the size of an agent's packs to its row and change no count, and reading them
costs at most the larger of a fifth and 25 ms more over 100,000 events."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from server.core.grant_sql import LIVE_GRANT
from server.identity.app.me_routes import (
    _CROSS_NAMESPACE_SCOPES,
    _SHARING_RECALL_OPS,
    _SHARING_WRITE_OPS,
    _sharing_agent_statement,
)
from server.observability.store.event_reads import MASKED_EVENTS
from tests.integration._resources import unique_org

pytestmark = pytest.mark.slow

# The namespaces the caller holds a live grant on, as the route selects them.
_GRANTS = f"""
    SELECT namespace FROM loom.namespace_grants FINAL
    WHERE org = {{org:String}}
      AND lower(subject) IN {{subs:Array(String)}}
      AND {LIVE_GRANT}
"""

# The statement before it read the pack rows: no `context.pack` predicate and none of
# the four pack aggregates.
_WITHOUT_PACKS = f"""
    SELECT agent, namespace,
           countIf(operation IN {{wops:Array(String)}}) AS writes,
           countIf(operation IN {{rops:Array(String)}}) AS recalls,
           countIf(operation IN {{rops:Array(String)}}
                   AND args['namespace_scope'] IN {{cross:Array(String)}}) AS cross_ns
    FROM {MASKED_EVENTS}
    WHERE org = {{org:String}}
      AND namespace IN ({_GRANTS})
      AND ts > now() - INTERVAL 7 DAY
      AND (operation IN {{wops:Array(String)}} OR operation IN {{rops:Array(String)}})
      AND success = true
      AND agent != ''
    GROUP BY agent, namespace
    ORDER BY writes + recalls DESC
"""


def _owner(control_plane_url: str, mint_test_token: Any, namespaces: list[str]) -> tuple[str, str]:
    """An organization of the test's own whose `namespaces` one subject registered, so
    the subject holds a live grant on each: `(org, subject)`."""
    org, subject = unique_org("flow-packs"), f"owner-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(
        org=org, namespaces=namespaces, roles=["admin", "writer"], subject=subject
    )
    for namespace in namespaces:
        r = httpx.post(
            f"{control_plane_url}/v1/namespace.register",
            json={"org": org, "namespace": namespace, "owner_email": subject},
            headers={"Authorization": f"Bearer {token}"},
            timeout=60.0,
        )
        assert r.status_code == 200, r.text
    return org, subject


def _events(ch: Any, org: str, agent: str, operation: str, args: list[dict[str, str]]) -> None:
    """One successful event row of `agent` in the namespace `team` for each of `args`."""
    ch.insert(
        "loom.agent_events",
        [
            [org, "team", agent, "-", "-", operation, uuid.uuid4().hex, 1, True, "request", a]
            for a in args
        ],
        column_names=[
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "operation",
            "request_id",
            "latency_ms",
            "success",
            "kind",
            "args",
        ],
    )


def test_pack_rows_reach_the_summary_and_change_no_count(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the pack rows move an agent's `writes` or `recalls`, when an agent
    whose only rows are packs gains a row, when the median takes a pack row that
    recorded no size as zero, or when a figure differs from the rows inserted."""
    org, subject = _owner(control_plane_url, mint_test_token, ["team"])
    token = mint_test_token(
        org=org, namespaces=["team"], roles=["admin", "writer"], subject=subject
    )

    def summary() -> dict[str, Any]:
        r = httpx.get(
            f"{control_plane_url}/v1/me/sharing-summary",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60.0,
        )
        assert r.status_code == 200, r.text
        out: dict[str, Any] = r.json()
        return out

    _events(ch_client, org, "claude-code", "memory.set", [{}] * 4)
    _events(ch_client, org, "claude-code", "memory.search", [{}] * 6)
    before = summary()
    [row] = before["agent_namespaces"]
    assert (row["agent"], row["writes"], row["recalls"]) == ("claude-code", 4, 6)
    figures = ("pack_tokens_p50", "other_namespaces_tokens_max", "taken_up_memories_tokens_max")
    assert [row[f] for f in figures] == [None, None, None]

    sized = [
        {"out_pack_tokens": "100", "out_pack_sections": "memories=100"},
        {"out_pack_tokens": "300", "out_pack_sections": "other_namespaces=180,memories=120"},
        {
            "out_pack_tokens": "900",
            "out_pack_sections": "memories=500,taken_up_memories=250,other_namespaces=150",
        },
    ]
    # Two pack rows of a build that records no size.
    unsized = [{"out_token_budget": "1200"}] * 2
    _events(ch_client, org, "claude-code", "context.pack", [*sized, *unsized])
    _events(ch_client, org, "packs-only", "context.pack", sized)
    after = summary()
    [row] = after["agent_namespaces"]
    assert (row["agent"], row["writes"], row["recalls"]) == ("claude-code", 4, 6)
    assert [row[f] for f in figures] == [300, 180, 250]
    for key in ("totals", "agents", "namespaces"):
        assert after[key] == before[key], key
    assert not any(set(a) & set(figures) for a in after["agents"])


async def test_the_summary_over_100k_events_stays_within_a_fifth_of_before(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when, over 100,000 event rows of one organization of which one in twenty
    is a pack row, the statement the route builds takes more than a fifth longer than
    the statement without the pack predicate and aggregates (the fastest of nine runs
    each by `system.query_log`, the run a busy machine disturbed least; the bound is the
    larger of a fifth and 25 ms more)."""
    from server.core.ch import get_client, query_tag

    namespaces = [f"ns-{n}" for n in range(4)]
    org, subject = _owner(control_plane_url, mint_test_token, namespaces)
    ch_client.command(
        "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id,"
        " operation, request_id, latency_ms, success, kind, args)"
        " SELECT now64(3) - toIntervalSecond(number % 500000), {org:String},"
        " concat('ns-', toString(intDiv(number, 50) % 4)), concat('agent-', toString(number % 50)),"
        " '-', '-', multiIf(intDiv(number, 200) % 20 = 0, 'context.pack',"
        " intDiv(number, 200) % 2 = 0, 'memory.set', 'memory.search'),"
        " toString(number), 1, true, 'request',"
        " if(intDiv(number, 200) % 20 = 0,"
        "    map('out_pack_tokens', toString(500 + number % 1500), 'out_pack_sections',"
        "        concat('memories=', toString(300 + number % 900), ',other_namespaces=',"
        "               toString(number % 400), ',taken_up_memories=', toString(number % 300))),"
        "    map('namespace_scope', if(number % 3 = 0, 'all_mine', 'this')))"
        " FROM numbers(100000)",
        parameters={"org": org},
    )
    params = {
        "org": org,
        "subs": [subject],
        "wops": _SHARING_WRITE_OPS,
        "rops": _SHARING_RECALL_OPS,
        "cross": list(_CROSS_NAMESPACE_SCOPES),
    }
    statements = {"with": _sharing_agent_statement(_GRANTS), "without": _WITHOUT_PACKS}
    tag = f"test.flow-packs-{uuid.uuid4().hex[:12]}"
    client = get_client()
    await client.connect()
    try:
        answers: dict[str, list[dict[str, Any]]] = {}
        # In turns, so a busy moment of the machine falls on both.
        for _ in range(9):
            for name, sql in statements.items():
                with query_tag(f"{tag}-{name}"):
                    answers[name] = await client.query_all(sql, params=params)
    finally:
        await client.disconnect()
    # The pack rows change no count: the same rows, and every one carries a median.
    # Sorted, because every pair ties on the statement's order.
    counts = ("agent", "namespace", "writes", "recalls", "cross_ns")
    assert len(answers["with"]) == 200
    assert sorted([r[c] for c in counts] for r in answers["with"]) == sorted(
        [r[c] for c in counts] for r in answers["without"]
    )
    assert all(int(r["pack_rows"]) == 25 for r in answers["with"])

    ch_client.command("SYSTEM FLUSH LOGS query_log")

    def fastest_ms(name: str) -> int:
        rows = ch_client.query(
            "SELECT query_duration_ms FROM system.query_log WHERE log_comment = {tag:String}"
            " AND type = 'QueryFinish' AND event_date >= yesterday()",
            parameters={"tag": f"{tag}-{name}"},
        ).result_rows
        assert len(rows) == 9, (name, rows)
        return min(int(ms) for (ms,) in rows)

    without, with_packs = fastest_ms("without"), fastest_ms("with")
    print(f"fastest of nine runs: without the pack rows {without} ms, with them {with_packs} ms")
    assert with_packs <= max(1.2 * without, without + 25), (without, with_packs)
