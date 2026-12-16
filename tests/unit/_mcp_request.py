"""Dispatch one JSON-RPC request in process, gated and observed as `/mcp` does,
without the endpoint's `loom_op` routing and screen."""

from __future__ import annotations

from typing import Any

from server.transport import mcp


async def handle_request(
    payload: Any,
    auth: Any = None,
    client_name: str | None = None,
    mcp_session_id: str = "",
    schema_profile: str | None = None,
    toolset: str | None = None,
) -> dict[str, Any] | None:
    async def dispatch(req: Any) -> dict[str, Any] | None:
        return await mcp._dispatch_request(
            req, auth, client_name, mcp_session_id, schema_profile, toolset
        )

    return await mcp._gate_and_observe(payload, headers={}, dispatch=dispatch, auth=auth)
