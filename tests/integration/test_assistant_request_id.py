"""The assistant's chat route answers under the caller's request id: the response echoes
it and the answer's ledger row carries it, so a client's id finds the row. An id the
server would not keep is replaced by a fresh one, which the response echoes instead.

Each request is refused before any model call (its `messages` is not a list), so the
test needs no provider and runs with or without a configured model and with auth on or
off."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

ROUTE = "/v1/assistant/chat/completions"


def _refused(base_url: str, token: str, ns: str, request_id: str) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Loom-Namespace": ns,
        "X-Request-Id": request_id,
    }
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        r = client.post(ROUTE, headers=headers, json={"messages": "not a list"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text
    return r


def _row_error(ch_client: Any, org: str, request_id: str) -> str:
    def recorded() -> str | None:
        rows = ch_client.query(
            "SELECT error_code FROM loom.agent_events WHERE org = {org:String}"
            " AND operation = 'assistant.ask' AND request_id = {rid:String}",
            parameters={"org": org, "rid": request_id},
        ).result_rows
        return rows[0][0] if rows else None

    return wait_until(recorded, max_wait=30, description="the answer's ledger row")


def test_a_chat_request_keeps_the_callers_request_id(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("asst-rid"), "notes"
    token = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    sent = uuid.uuid4().hex
    r = _refused(control_plane_url, token, ns, sent)
    assert r.headers["X-Request-Id"] == sent
    assert _row_error(ch_client, org, sent) == "VALIDATION_FAILED"


def test_an_invalid_request_id_is_replaced_by_a_fresh_one(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("asst-rid"), "notes"
    token = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    made = _refused(control_plane_url, token, ns, "bad id!").headers["X-Request-Id"]
    assert str(uuid.UUID(made)) == made
    assert _row_error(ch_client, org, made) == "VALIDATION_FAILED"
