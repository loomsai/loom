"""A 429 names the bucket that refused it, against a running server: a namespace whose
`knowledge.search` bucket holds one token refuses the next search with `tier`
`namespace`, in the HTTP answer's `detail` and in the MCP tool result's
`structuredContent`."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from tests.integration._eventually import overrides_adopted_sync
from tests.integration._resources import minted_identity


def _admin_headers() -> dict[str, str]:
    token = os.environ.get("LOOM_API_KEY")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _override(base: str, body: dict[str, Any]) -> None:
    r = httpx.post(
        f"{base}/v1/admin/ratelimit.set", json=body, headers=_admin_headers(), timeout=30
    )
    assert r.status_code == 200, r.text[:400]


def test_a_namespace_refusal_names_its_tier_over_http_and_mcp(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    who = minted_identity(mint_test_token, "rl-tier")
    ns = f"rl-tier-{uuid.uuid4().hex[:8]}"
    key = {"namespace": ns, "op_class": "knowledge.search"}
    search = {"org": who["org"], "namespace": ns, "query": "ferry timetable"}
    headers = {"Authorization": f"Bearer {who['token']}"}
    _override(control_plane_url, {**key, "capacity": 1, "rate": 0.01})
    try:
        overrides_adopted_sync()
        with httpx.Client(base_url=control_plane_url, headers=headers, timeout=60) as http:
            assert http.post("/v1/knowledge.search", json=search).status_code == 200
            refused = http.post("/v1/knowledge.search", json=search)
            assert refused.status_code == 429, refused.text[:400]
            detail = refused.json()["detail"]
            assert (detail["code"], detail["tier"]) == ("RATE_LIMITED", "namespace")

            call = {"name": "loom_knowledge_search", "arguments": search}
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
            mcp_headers = {
                "Mcp-Session-Id": uuid.uuid4().hex,
                "Accept": "application/json, text/event-stream",
            }
            r = http.post("/mcp", json=rpc, headers=mcp_headers)
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result["isError"] is True, result
        held = result["structuredContent"]
        assert (held["code"], held["tier"]) == ("RATE_LIMITED", "namespace")
    finally:
        _override(control_plane_url, {**key, "clear": True})
