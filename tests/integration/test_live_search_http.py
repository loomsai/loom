"""`search.query` with `live` and no connected source to search: the live section lists
its own leg, `skipped` with `not_configured`, no source's leg, and serves no live hit."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


async def test_a_live_search_with_no_connected_source_lists_no_source_leg(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a live search with nothing to search reads other than `skipped` with
    `not_configured`, lists a `live:<name>` leg or serves a live hit. The request is a
    person's signed-in session and declares session protection, as live search requires;
    a server that does not serve live search (auth off, or mirrored sources off) reads
    `not_permitted`, and the test skips."""
    org, namespace = unique_org("live-none"), f"ln-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(
        org=org,
        namespaces=[namespace],
        roles=["writer"],
        subject="ferry-rider@example.com",
        is_service_account=False,
        session_id=f"session-{uuid.uuid4().hex[:8]}",
    )
    body = {
        "org": org,
        "namespace": namespace,
        "query": "when does the harbor ferry leave",
        "live": True,
        "sections": ["memory"],
        "coverage": "full",
    }
    headers = {"Authorization": f"Bearer {token}", "x-loom-session-protection": "v1"}
    async with httpx.AsyncClient(timeout=60.0) as client:

        async def send() -> httpx.Response:
            return await client.post(
                f"{control_plane_url}/v1/search.query", json=body, headers=headers
            )

        answer = await past_rate_limit(send)
    assert answer.status_code == 200, answer.text[:300]
    out = answer.json()
    legs = {leg["leg"]: leg for leg in out["coverage"]["legs"]}
    if legs["live"].get("reason") == "not_permitted":
        pytest.skip("needs a server with auth and LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED on")
    assert (legs["live"]["state"], legs["live"].get("reason")) == ("skipped", "not_configured")
    assert [name for name in legs if name.startswith("live:")] == []
    assert out.get("live") is None
