"""MCP transport: the Server Card at `GET /mcp/server-card`, read before a client connects.
Public by design: the registry listing, this build's versions and this host's MCP URL.
Leaf: it never imports `server.transport.mcp`."""

from __future__ import annotations

import copy
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from server import __version__
from server.auth.public_url import own_origin
from server.transport.mcp_config import MCP_SUPPORTED_PROTOCOL_VERSIONS

SERVER_CARD_PATH = "/mcp/server-card"
MEDIA_TYPE = "application/mcp-server-card+json"
CARD_SCHEMA = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"

# server.json's listing fields; that file does not ship, so a unit test holds the two equal.
_LISTING: dict[str, Any] = {
    "name": "io.github.ClickHouse/loom",
    "title": "ClickHouse Loom",
    "description": (
        "The context plane for coding agents: memory, code and docs, flagged when code changes."
    ),
    "websiteUrl": "https://loom.clickhouse.com/docs/",
    "repository": {"url": "https://github.com/ClickHouse/loom", "source": "github"},
    "icons": [
        {
            "src": "https://raw.githubusercontent.com/ClickHouse/loom/main/integrations/claude-code-plugin/assets/icon.png",
            "mimeType": "image/png",
            "sizes": ["1024x1024"],
        }
    ],
}
_AUTHORIZATION: dict[str, Any] = {
    "name": "Authorization",
    "description": (
        "A writer token from the dashboard (Settings, Tokens) or `loom mint-token`; "
        "leave the header out when the server signs in through the browser"
    ),
    "value": "Bearer {token}",
    "isRequired": False,
    "isSecret": True,
    "variables": {
        "token": {
            "description": "Loom writer token (JWT)",
            "isRequired": True,
            "isSecret": True,
        }
    },
}

router = APIRouter()


def server_card(mcp_url: str) -> dict[str, Any]:
    """The card of a server whose MCP endpoint is `mcp_url`."""
    return {
        "$schema": CARD_SCHEMA,
        **copy.deepcopy(_LISTING),
        "version": __version__,
        "remotes": [
            {
                "type": "streamable-http",
                "url": mcp_url,
                "headers": [copy.deepcopy(_AUTHORIZATION)],
                "supportedProtocolVersions": list(MCP_SUPPORTED_PROTOCOL_VERSIONS),
            }
        ],
    }


@router.get(SERVER_CARD_PATH, summary="MCP Server Card: who this server is and where to connect")
async def server_card_route(request: Request) -> JSONResponse:
    # Public metadata only, so any site may read it.
    return JSONResponse(
        server_card(f"{own_origin(request)}/mcp"),
        media_type=MEDIA_TYPE,
        headers={"Access-Control-Allow-Origin": "*"},
    )


def attach(app: FastAPI) -> None:
    app.include_router(router)
