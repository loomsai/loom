"""The assistant's refusals name their reason, the client's outcome and a fixed next step,
against a live server that enforces auth.

The op path's refusals before the assistant's own checks need no model. The refusals
the assistant's own checks make run only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states
that the server's assistant answers with its offline provider
(`LOOM_ASSISTANT_PROVIDER=fake`), as `test_assistant_history.py` runs.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._resources import auth_on, past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
MISCONFIGURED = "The assistant is misconfigured; the team has been told."
TOO_LONG = "Your message is over 20,000 characters; send the relevant part."
# The fields a client acts on; the message names the request's own namespace.
_FIELDS = ("code", "reason", "outcome", "next_step", "retryable", "category")


def _fields(r: httpx.Response) -> dict[str, Any]:
    detail = r.json()["detail"]
    return {name: detail.get(name) for name in _FIELDS}


async def _asked(client: httpx.AsyncClient, token: str, body: dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    return await past_rate_limit(
        lambda: client.post("/v1/assistant.ask", json=body, headers=headers)
    )


async def test_a_refused_question_names_its_reason_and_next_step(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org, tag = unique_org("asst-refusals"), uuid.uuid4().hex[:6]
    ns, other = f"notes-{tag}", f"other-{tag}"
    writer = mint_test_token(org=org, namespaces=[other], roles=["writer"], subject="writer")
    reader = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        # A writer of another namespace: its configured token cannot read this one.
        refused = await _asked(client, writer, {"org": org, "namespace": ns, "question": "q"})
        assert refused.status_code == 403, refused.text
        assert _fields(refused) == {
            "code": "AUTH_INSUFFICIENT",
            "reason": "no_read",
            "outcome": "misconfigured",
            "next_step": MISCONFIGURED,
            "retryable": False,
            "category": "configuration",
        }
        long = await _asked(client, reader, {"org": org, "namespace": ns, "question": "q" * 20_001})
        assert long.status_code == 422, long.text
        assert _fields(long) == {
            "code": "VALIDATION_FAILED",
            "reason": "question_too_long",
            "outcome": "too_long",
            "next_step": TOO_LONG,
            "retryable": False,
            "category": "input",
        }
        # Another org's namespace answers as a namespace that does not exist, so the
        # answer tells neither apart.
        foreign = {"org": unique_org("asst-foreign"), "namespace": ns, "question": "q"}
        absent = {"org": org, "namespace": f"absent-{tag}", "question": "q"}
        across = await _asked(client, reader, foreign)
        missing = await _asked(client, reader, absent)
        assert across.status_code == missing.status_code == 403, (across.text, missing.text)
        assert _fields(across) == _fields(missing) == _fields(refused)


async def test_a_token_that_expires_before_an_answer_could_is_refused_alike_on_both_surfaces(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"reaches the assistant's own checks: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org, ns = unique_org("asst-expiring"), f"notes-{uuid.uuid4().hex[:6]}"
    # Shorter than the shortest an answer may run.
    short = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="reader", ttl_seconds=60
    )
    question = "What changed this week?"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        op = await _asked(client, short, {"org": org, "namespace": ns, "question": question})
        headers = {"Authorization": f"Bearer {short}", "X-Loom-Namespace": ns}
        route = await past_rate_limit(
            lambda: client.post(
                "/v1/assistant/chat/completions",
                json={"messages": [{"role": "user", "content": question}]},
                headers=headers,
            )
        )
    for answered in (op, route):
        assert answered.status_code == 403, answered.text
        detail = answered.json()["detail"]
        assert 0 <= detail["left_s"] <= 60
        assert answered.headers["X-Request-Id"]
    assert (
        _fields(op)
        == _fields(route)
        == {
            "code": "AUTH_INSUFFICIENT",
            "reason": "token_expires_soon",
            "outcome": "misconfigured",
            "next_step": MISCONFIGURED,
            "retryable": False,
            "category": "configuration",
        }
    )
