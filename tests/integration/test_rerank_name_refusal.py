"""A rerank name no install can run is refused on the wire: memory.search naming an unknown
`builtin:local` alias answers 422 VALIDATION_FAILED over HTTP and a VALIDATION_FAILED tool
error over MCP, each naming the pinned aliases. An unknown alias is refused with or without
fastembed, so this holds on any server. Skips without LOOM_BASE_URL."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx

from tests.integration._resources import unique_org

NOPE = "builtin:local:nope"
WHY = "unknown local reranker 'nope'"


def test_an_unknown_local_alias_is_refused_over_http_and_mcp(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the name reaches the search unchecked, where the reranker would keep the
    fused order on every call with nothing in the reply but a `degraded` note."""
    org, ns = unique_org("rerank-name"), f"rn-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="sa:rerank-name")
    asked = {"namespace": ns, "query": "deploy window", "rerank": NOPE}
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as c:
        r = c.post(
            "/v1/memory.search",
            json={"org": org, **asked},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 422, r.text[:400]
        detail = r.json()["detail"]
        assert detail["code"] == "VALIDATION_FAILED", detail
        assert [e["loc"] for e in detail["errors"]] == [["rerank"]], detail
        said = json.dumps(detail)
        assert WHY in said and "jina-v1-tiny" in said and "jina-v1-turbo" in said, detail

        # memory.search is off the curated toolsets (loom_search covers it); the assistant
        # toolset lists it as its own tool.
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_memory_search", "arguments": asked},
        }
        r = c.post(
            "/mcp?toolset=assistant",
            json=rpc,
            headers={
                "Authorization": f"Bearer {token}",
                "Mcp-Session-Id": uuid.uuid4().hex,
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r.status_code == 200, r.text[:400]
        res = r.json()["result"]
        assert res["isError"] is True, res
        assert res["structuredContent"]["code"] == "VALIDATION_FAILED", res
        said = json.dumps(res)
        assert WHY in said and "jina-v1-tiny" in said and "jina-v1-turbo" in said, res
