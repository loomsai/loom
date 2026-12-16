"""A code call made over HTTP records who made it. The outcome row carries the identity
tuple the body named and the session, client and actor the request's headers and token
carried; a refused code read's trace row carries the same. A `user_id` erasure deletes
the trace and outcome rows made with that user's token, though they name no user id,
and leaves another user's."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

pytestmark = pytest.mark.slow  # a user erasure saga

# What a code hook declares on a call (`lib/prompt-context.mjs`), with its client.
_HOOK = {
    "X-Loom-Client": "codex",
    "X-Loom-Conversation-Id": "sess-identity-1",
    "X-Loom-Call-Origin": "hook",
}


def _post(
    base: str, token: str, op: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=120.0) as c:
        return c.post(
            f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}", **(headers or {})}
        )


def _rows(ch: Any, table: str, columns: str, org: str, ns: str) -> list[tuple[Any, ...]]:
    return ch.query(
        f"SELECT {columns} FROM loom.{table} "
        "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY actor",
        parameters={"org": org, "ns": ns},
    ).result_rows


def _both(ch: Any, table: str, columns: str, org: str, ns: str) -> list[tuple[Any, ...]]:
    """The two rows the calls wrote once both have landed (the inserts are not waited
    for), else none."""
    rows = _rows(ch, table, columns, org, ns)
    return rows if len(rows) == 2 else []


def _call_as(base: str, token: str, org: str, ns: str, headers: dict[str, str]) -> None:
    """One outcome and one refused code read, as the token's principal."""
    outcome = {
        "org": org,
        "namespace": ns,
        "agent": "reviewer",
        "action": "shunt_pass",
        "targets": ["Read"],
        "source": "modified",
        "tokens_saved": 7,
        "spans": ["src/a.py:1-3"],
    }
    r = _post(base, token, "code.outcome", outcome, headers)
    assert r.status_code == 200 and r.json()["recorded"] is True, r.text
    refused = {"org": org, "namespace": ns, "query": "needle", "top_k": 0}
    assert _post(base, token, "code.search", refused, headers).status_code == 422


def test_code_calls_record_their_caller_and_a_user_erasure_reaches_them(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    org, ns = unique_org("code-identity"), "code-identity"
    alice, bob = f"alice-{uuid.uuid4().hex[:6]}", f"bob-{uuid.uuid4().hex[:6]}"

    def person(subject: str) -> str:
        return mint_test_token(
            org=org, namespaces=[ns], roles=["writer"], subject=subject, is_service_account=False
        )

    _call_as(control_plane_url, person(alice), org, ns, _HOOK)
    _call_as(control_plane_url, person(bob), org, ns, {})

    outcome_cols = (
        "actor, trace_run_id, action, targets, source, tokens_saved, spans, "
        "agent, user_id, session_id, client"
    )
    outcomes = wait_until(
        lambda: _both(ch_client, "code_search_outcome", outcome_cols, org, ns),
        description="both outcome rows",
    )
    shared = ("", "shunt_pass", ["Read"], "modified", 7, ["src/a.py:1-3"], "reviewer", "-")
    assert outcomes == [
        (f"human:{alice}", *shared, "sess-identity-1", "codex"),
        (f"human:{bob}", *shared, "-", "sdk"),
    ]
    trace_cols = "actor, op, route, error_code, agent, user_id, session_id, client, origin"
    traces = wait_until(
        lambda: _both(ch_client, "code_search_trace", trace_cols, org, ns),
        description="both trace rows",
    )
    refused = ("code.search", "validation_failed", "VALIDATION_FAILED", "-", "-")
    assert traces == [
        (f"human:{alice}", *refused, "sess-identity-1", "codex", "hook"),
        (f"human:{bob}", *refused, "-", "sdk", "unknown"),
    ]

    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    erasure = {"org": org, "scope_type": "user_id", "scope_value": alice, "requester": "ops@x.com"}
    r = _post(control_plane_url, admin, "erasure.request", erasure)
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["status"] == "completed", result
    steps = {s["step"]: s for s in result["steps"]}
    assert steps["code_search_trace.delete"]["rows_affected"] == 2
    assert [r[0] for r in _rows(ch_client, "code_search_outcome", "actor", org, ns)] == [
        f"human:{bob}"
    ]
    assert [r[0] for r in _rows(ch_client, "code_search_trace", "actor", org, ns)] == [
        f"human:{bob}"
    ]
