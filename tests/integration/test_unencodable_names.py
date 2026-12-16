"""A name UTF-8 cannot encode (a lone surrogate, half of a UTF-16 pair) is refused with
422 `VALIDATION_FAILED`, end to end against the running control plane: a key where its
statement would bind it, an identity field at both transports. A name that encodes is
served.

Every body is sent as bytes: a client's JSON encoder may refuse or rewrite such a string.
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx
import pytest

LONE = "\ud800"


def _identity(agent: Any) -> dict[str, str]:
    return {"org": agent.org, "namespace": agent.namespace, "agent": agent.agent}


async def _post(client: httpx.AsyncClient, path: str, body: dict[str, Any]) -> httpx.Response:
    # `json.dumps` writes a lone surrogate as its six-character escape.
    return await client.post(
        path,
        content=json.dumps(body).encode("ascii"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {os.environ['LOOM_API_KEY']}",
        },
    )


@pytest.mark.asyncio
async def test_a_delete_naming_a_key_utf8_cannot_encode_is_refused(
    agent: Any, control_plane_url: str
) -> None:
    """Fails when the key reaches the driver, where no statement can carry it, or when
    the refusal touches the key the request did not name."""
    await agent.memory.set("deploy-target", {"region": "eu"}, memory_type="semantic")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as client:
        refused = await _post(
            client, "/v1/memory.delete", {**_identity(agent), "memory_key": f"deploy-target{LONE}"}
        )
    assert refused.status_code == 422, refused.text[:400]
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert "deploy-target" not in detail["message"]
    kept = await agent.memory.get("deploy-target")
    assert kept is not None and kept["value"] == {"region": "eu"}


@pytest.mark.asyncio
async def test_an_identity_field_utf8_cannot_encode_is_refused_on_both_transports(
    agent: Any, control_plane_url: str
) -> None:
    """Fails when either transport lets the field through to its gates."""
    await agent.memory.set("deploy-target", {"region": "eu"}, memory_type="semantic")
    args = {**_identity(agent), "user_id": f"alice{LONE}", "memory_key": "deploy-target"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as client:
        over_http = await _post(client, "/v1/memory.get", args)
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_memory_get", "arguments": args},
        }
        over_mcp = await _post(client, "/mcp", call)
    assert over_http.status_code == 422, over_http.text[:400]
    detail = over_http.json()["detail"]
    assert (detail["code"], detail["field"]) == ("VALIDATION_FAILED", "user_id")
    assert "user_id" in detail["message"] and "alice" not in detail["message"]

    assert over_mcp.status_code == 200, over_mcp.text[:400]
    result = over_mcp.json()["result"]
    assert result["isError"] is True
    refusal = result["structuredContent"]
    assert (refusal["code"], refusal["field"]) == ("VALIDATION_FAILED", "user_id")
    assert refusal["message"] == detail["message"]


@pytest.mark.asyncio
async def test_a_key_of_non_ascii_text_and_an_escaped_emoji_pair_is_served(
    agent: Any, control_plane_url: str
) -> None:
    """Fails when the refusal reaches text that encodes: accents, CJK, and an emoji a
    client escaped as its two UTF-16 halves."""
    key = "clé-中文-\U0001f600"
    body = {**_identity(agent), "memory_key": key}
    sent = json.dumps(body)
    assert "\\ud83d\\ude00" in sent  # the pair, as two escapes
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as client:
        written = await _post(
            client, "/v1/memory.set", {**body, "value": {"v": 1}, "memory_type": "semantic"}
        )
        assert written.status_code == 200, written.text[:400]
        assert written.json()["memory_key"] == key
        read = await _post(client, "/v1/memory.get", body)
        assert read.status_code == 200, read.text[:400]
        assert read.json()["found"] is True and read.json()["value"] == {"v": 1}
        deleted = await _post(client, "/v1/memory.delete", body)
        assert deleted.status_code == 200, deleted.text[:400]
        assert deleted.json()["tombstoned"] is True
        gone = await _post(client, "/v1/memory.get", body)
    assert gone.status_code == 200 and gone.json()["found"] is False, gone.text[:400]
