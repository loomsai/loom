"""GET /mcp/server-card serves the MCP Server Card: no token, this build's version and MCP URL."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
OWN = "https://loom.example.test"
SUFFIX = "orgs.example.test"
CARD_SCHEMA = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"
MEDIA_TYPE = "application/mcp-server-card+json"
# The v1 Server Card schema's patterns for ServerCard.name and Remote.url.
_NAME = re.compile(r"^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$")
_REMOTE_URL = re.compile(r"^(https?://[^\s]+|\{[a-zA-Z_][a-zA-Z0-9_]*\}[^\s]*)$")

pytestmark = pytest.mark.skipif(
    os.environ.get("LOOM_SKIP_APP_IMPORT") == "1", reason="app import disabled"
)


@pytest.fixture(autouse=True)
def auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment with auth on and a public URL, no router and no org hosts."""
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    monkeypatch.setattr(settings, "public_base_url", OWN)
    monkeypatch.setattr(settings, "org_host_suffix", "")
    monkeypatch.setattr(settings, "cell", "")


def _get(base_url: str = "http://testserver", headers: dict[str, str] | None = None) -> Any:
    from starlette.testclient import TestClient

    from server.main import app

    return TestClient(app, base_url=base_url).get("/mcp/server-card", headers=headers or {})


def test_the_card_is_served_without_a_token() -> None:
    r = _get()
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == MEDIA_TYPE
    assert r.headers["access-control-allow-origin"] == "*"


def test_the_card_names_this_servers_mcp_url_and_build() -> None:
    import server
    from server.transport.mcp_config import MCP_SUPPORTED_PROTOCOL_VERSIONS

    card = _get().json()
    assert card["version"] == server.__version__
    (remote,) = card["remotes"]
    assert remote["type"] == "streamable-http"
    assert remote["url"] == f"{OWN}/mcp"
    assert remote["supportedProtocolVersions"] == list(MCP_SUPPORTED_PROTOCOL_VERSIONS)


def test_a_loopback_server_without_a_public_url_names_the_request_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "public_base_url", "")
    card = _get(base_url="http://localhost:7777").json()
    assert card["remotes"][0]["url"] == "http://localhost:7777/mcp"


def test_on_an_org_host_the_card_names_that_hosts_mcp_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "org_host_suffix", SUFFIX)
    card = _get(base_url=f"https://acme.{SUFFIX}").json()
    assert card["remotes"][0]["url"] == f"https://acme.{SUFFIX}/mcp"


def test_a_bearer_changes_nothing_and_the_card_holds_no_caller_data() -> None:
    from server.auth.jwt import mint_token

    token = mint_token(
        subject="card-reader@acme",
        org="acme",
        namespaces=["private-ns"],
        roles=["writer"],
        ttl_seconds=300,
        is_service_account=True,
    )
    bare = _get()
    for headers in ({"Authorization": "Bearer not-a-token"}, {"Authorization": f"Bearer {token}"}):
        r = _get(headers=headers)
        assert r.status_code == 200 and r.json() == bare.json()
    assert "acme" not in bare.text and "private-ns" not in bare.text
    assert set(bare.json()) == {
        "$schema",
        "name",
        "title",
        "description",
        "version",
        "websiteUrl",
        "repository",
        "icons",
        "remotes",
    }


def test_the_card_keeps_the_shape_the_v1_schema_requires() -> None:
    card = _get().json()
    assert card["$schema"] == CARD_SCHEMA
    assert _NAME.fullmatch(card["name"]) and len(card["name"]) <= 200
    assert 0 < len(card["description"]) <= 100
    assert 0 < len(card["title"]) <= 100
    assert 0 < len(card["version"]) <= 255
    assert card["repository"]["url"] and card["repository"]["source"]
    assert all(icon["src"] for icon in card["icons"])
    assert _REMOTE_URL.fullmatch(card["remotes"][0]["url"])


def test_the_card_carries_the_registry_listing() -> None:
    """server.json does not ship with the server, so the card keeps its own copy."""
    listing = json.loads((ROOT / "server.json").read_text())
    card = _get().json()
    for field in ("name", "title", "description", "websiteUrl", "repository", "icons"):
        assert card[field] == listing[field], field
    assert card["remotes"][0]["headers"] == listing["remotes"][0]["headers"]


def test_each_card_is_its_own_copy() -> None:
    from server.transport.mcp_server_card import server_card

    first = server_card("https://a.example/mcp")
    first["icons"].clear()
    first["remotes"][0]["headers"].clear()
    second = server_card("https://b.example/mcp")
    assert second["icons"] and second["remotes"][0]["headers"]
