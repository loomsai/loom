"""The MCP transport serves Loom's memory and code skills through the skills
extension (`io.modelcontextprotocol/skills`).

A client that declares the extension is answered with it; `skills/list` and
`skills/get` carry each skill's frontmatter and the digest and size of every
file, and `resources/read` returns the bytes they describe. A client that does
not declare it, a connection that names the plugin profile and a deployment with the
setting off get the answers the transport gives without skills. A skill is
served only where the connection lists the tool it routes to.

Hermetic: the primer render is stubbed; the endpoint runs in-process.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.transport.mcp as mcp
from server.code.domain.scope import reset_code_scope, set_code_scope
from server.core import served_skills
from server.settings import settings
from server.transport import mcp_skills
from server.transport.mcp_config import INVALID_PARAMS, METHOD_NOT_FOUND
from server.transport.mcp_skills import SKILLS_EXTENSION
from tests.unit._mcp_request import handle_request

ROOT = Path(__file__).resolve().parents[2]
PRIMITIVES = {"tools": {}, "prompts": {}, "resources": {}}
DECLARES = {"capabilities": {"roots": {}, "extensions": {SKILLS_EXTENSION: {}}}}
MEMORY = "skill://loom-memory/SKILL.md"
CODE = "skill://loom-code/SKILL.md"
# The profiles `plugin_profile` gives a connection whose URL names the plugin profile.
PLUGIN_PROFILES = ("plugin", "Plugin", "plugin-memory", "plugin-code")


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _instructions(
        auth: Any,
        toolset: str | None = None,
        *,
        schema_profile: str | None = None,
        client_name: str | None = None,
    ) -> str:
        return "PRIMER"

    monkeypatch.setattr(mcp, "_initialize_instructions", _instructions)
    monkeypatch.setattr(settings, "mcp_skills_enabled", True)
    monkeypatch.setattr(settings, "mcp_toolset", "core")
    monkeypatch.setattr(settings, "mcp_code_tools", False)


def _rpc(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    toolset: str | None = "coding",
    schema_profile: str | None = None,
) -> dict[str, Any]:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    resp = asyncio.run(
        handle_request(payload, auth=None, toolset=toolset, schema_profile=schema_profile)
    )
    assert resp is not None
    return resp


def _listed(**connection: Any) -> list[dict[str, Any]]:
    return _rpc("skills/list", **connection)["result"]["skills"]


# ---- capability negotiation ----


def test_a_client_that_declares_the_extension_is_answered_with_it() -> None:
    capabilities = _rpc("initialize", DECLARES)["result"]["capabilities"]
    assert capabilities == {**PRIMITIVES, "extensions": {SKILLS_EXTENSION: {}}}


def test_a_client_that_does_not_declare_it_gets_the_three_primitives() -> None:
    for params in ({}, {"capabilities": {"roots": {}}}, {"capabilities": {"extensions": {}}}):
        assert _rpc("initialize", params)["result"]["capabilities"] == PRIMITIVES


def test_discover_declares_it_to_a_client_whose_request_metadata_does() -> None:
    meta = {"io.modelcontextprotocol/clientCapabilities": {"extensions": {SKILLS_EXTENSION: {}}}}
    declared = _rpc("server/discover", {"_meta": meta})["result"]["capabilities"]
    assert declared == {**PRIMITIVES, "extensions": {SKILLS_EXTENSION: {}}}
    assert _rpc("server/discover")["result"]["capabilities"] == PRIMITIVES


def test_serving_skills_changes_no_answer_of_a_client_that_does_not_declare_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = [
        ("initialize", {"capabilities": {"roots": {}}}),
        ("server/discover", {}),
        ("tools/list", {}),
        ("prompts/list", {}),
        ("resources/list", {}),
        ("resources/read", {"uri": "loom://nope"}),
    ]

    def answers() -> list[str]:
        return [
            json.dumps(_rpc(method, params, toolset=toolset))
            for toolset in (None, "coding", "all")
            for method, params in requests
        ]

    served = answers()
    monkeypatch.setattr(settings, "mcp_skills_enabled", False)
    assert served == answers()


def test_the_skill_files_are_not_in_the_resource_listing() -> None:
    uris = [r["uri"] for r in _rpc("resources/list")["result"]["resources"]]
    assert uris == ["loom://primer"]


# ---- skills/list, skills/get, resources/read ----


def test_list_returns_each_skill_with_its_frontmatter_and_every_file() -> None:
    result = _rpc("skills/list")["result"]
    assert result["resultType"] == "complete"
    assert result["ttlMs"] > 0 and result["cacheScope"] == "public"
    assert "nextCursor" not in result
    assert [s["uri"] for s in result["skills"]] == [MEMORY, CODE]
    for skill in result["skills"]:
        name = skill["frontmatter"]["name"]
        assert set(skill["frontmatter"]) == {"name", "description"}
        # The skill's name is the last segment of its path, and its SKILL.md is a file.
        assert skill["uri"] == f"skill://{name}/SKILL.md"
        assert [r["uri"] for r in skill["resources"]] == [
            f"skill://{name}/SKILL.md",
            f"skill://{name}/reference.md",
        ]


def test_every_listed_digest_and_size_is_that_of_the_bytes_a_read_returns() -> None:
    for skill in _listed():
        for resource in skill["resources"]:
            result = _rpc("resources/read", {"uri": resource["uri"]})["result"]
            (content,) = result["contents"]
            assert content["uri"] == resource["uri"]
            assert content["mimeType"] == "text/markdown"
            raw = content["text"].encode("utf-8")
            assert resource["size"] == len(raw)
            assert resource["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
            assert result["ttlMs"] > 0 and result["cacheScope"] == "public"


def test_the_listed_frontmatter_is_the_one_the_served_skill_file_carries() -> None:
    for skill in _listed():
        text = _rpc("resources/read", {"uri": skill["uri"]})["result"]["contents"][0]["text"]
        assert text.startswith("---\n")
        assert yaml.safe_load(text.split("\n---\n", 1)[0][4:]) == skill["frontmatter"]


def test_get_returns_the_listed_entry_by_the_uri_of_its_skill_file() -> None:
    for skill in _listed():
        result = _rpc("skills/get", {"uri": skill["uri"]})["result"]
        assert result["skill"] == skill
        assert result["resultType"] == "complete"
        assert result["ttlMs"] > 0 and result["cacheScope"] == "public"


@pytest.mark.parametrize(
    "uri",
    ["skill://loom-status/SKILL.md", "skill://loom-memory/reference.md", "loom://primer", None],
)
def test_get_of_a_uri_that_is_no_served_skill_is_invalid_params(uri: str | None) -> None:
    error = _rpc("skills/get", {} if uri is None else {"uri": uri})["error"]
    assert error["code"] == INVALID_PARAMS
    assert "No skill is served at" in error["message"]


def test_a_read_of_a_file_no_skill_has_is_an_unknown_resource() -> None:
    for uri in ("skill://loom-memory/scripts/run.sh", "skill://loom-status/SKILL.md"):
        error = _rpc("resources/read", {"uri": uri})["error"]
        assert error == {"code": INVALID_PARAMS, "message": f"Unknown resource: {uri!r}"}


def test_no_served_file_is_a_script_or_tenant_data() -> None:
    entries, texts = served_skills.shipped()
    assert {uri.rsplit(".", 1)[1] for uri in texts} == {"md"}
    assert set(texts) == {r["uri"] for e in entries for r in e["resources"]}


# ---- which connection is served what ----


def test_a_skill_is_served_where_the_connection_lists_the_tool_it_routes_to() -> None:
    assert [s["uri"] for s in _listed(toolset="coding")] == [MEMORY, CODE]
    # The default toolset lists no code tool until the deployment turns them on.
    assert [s["uri"] for s in _listed(toolset=None)] == [MEMORY]
    assert _rpc("skills/get", {"uri": CODE}, toolset=None)["error"]["code"] == INVALID_PARAMS
    assert "error" in _rpc("resources/read", {"uri": CODE}, toolset=None)


def test_every_shipped_skill_names_the_tool_it_routes_to() -> None:
    shipped = {e["frontmatter"]["name"] for e in served_skills.shipped()[0]}
    assert shipped == set(mcp_skills._ROUTES_TO)


@pytest.mark.parametrize("toolset", ["readonly", "tasks", "tracker"])
def test_a_connection_that_lists_neither_tool_is_served_no_skill(toolset: str) -> None:
    assert _rpc("initialize", DECLARES, toolset=toolset)["result"]["capabilities"] == PRIMITIVES
    assert _rpc("skills/list", toolset=toolset)["error"]["code"] == METHOD_NOT_FOUND


def test_a_listing_of_the_code_tools_alone_is_served_the_code_skill_privately() -> None:
    token = set_code_scope("acme/code-repo")
    try:
        result = _rpc("skills/list", schema_profile="compact")["result"]
    finally:
        reset_code_scope(token)
    assert [s["uri"] for s in result["skills"]] == [CODE]
    # The served set followed the request's repository header.
    assert result["cacheScope"] == "private"
    assert _rpc("skills/list", schema_profile="compact")["result"]["cacheScope"] == "private"


# ---- a connection that names the plugin profile, and the setting ----


def _unserved(declares: dict[str, Any], **connection: Any) -> None:
    """The answers the transport gives without skills, under the capabilities the
    connection declares."""
    assert _rpc("initialize", DECLARES, **connection)["result"]["capabilities"] == declares
    for method in ("skills/list", "skills/get"):
        error = _rpc(method, {"uri": MEMORY}, **connection)["error"]
        assert error == {"code": METHOD_NOT_FOUND, "message": f"Method not found: {method!r}"}
    error = _rpc("resources/read", {"uri": MEMORY}, **connection)["error"]
    assert error == {"code": INVALID_PARAMS, "message": f"Unknown resource: {MEMORY!r}"}


@pytest.mark.parametrize("profile", PLUGIN_PROFILES)
def test_a_plugin_connection_is_served_no_skill(profile: str) -> None:
    # It lists no resource, and in code mode no prompt, and declares neither.
    prompts = {} if profile == "plugin-code" else {"prompts": {}}
    _unserved({"tools": {}, **prompts}, schema_profile=profile)


def test_with_the_setting_off_no_connection_is_served_a_skill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mcp_skills_enabled", False)
    _unserved(PRIMITIVES)
    _unserved(PRIMITIVES, toolset=None)


# ---- the endpoint: the URL a plugin ships, and the bearer ----


def _client(monkeypatch: pytest.MonkeyPatch, *, mode: str = "open") -> TestClient:
    monkeypatch.setattr(settings, "auth_required", mode != "open")
    monkeypatch.setattr(settings, "identity_provider", "single-user" if mode == "open" else "")
    monkeypatch.setattr(settings, "mcp_auth_mode", mode)
    monkeypatch.setattr(settings, "oauth_enabled", False)
    app = FastAPI()
    mcp.attach(app)
    return TestClient(app)


def _post(client: TestClient, query: str, method: str, params: dict[str, Any]) -> Any:
    return client.post(
        f"/mcp?{query}", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    )


@pytest.mark.parametrize("mode", ["both", "memory", "code"])
def test_the_url_the_claude_code_plugin_ships_is_served_no_skill(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    plugin = ROOT / "integrations/claude-code-plugin"
    entry = json.loads((plugin / ".mcp.json").read_text())
    manifest = json.loads((plugin / ".claude-plugin/plugin.json").read_text())
    assert entry["mcpServers"]["loom"]["url"] == "${user_config.server_url}"
    query = urlsplit(manifest["userConfig"]["server_url"]["default"]).query
    assert parse_qs(query) == {"toolset": ["coding"], "schema_profile": ["plugin"]}
    if mode != "both":
        query = f"{query}&mode={mode}"
    client = _client(monkeypatch)
    declared = _post(client, query, "initialize", DECLARES).json()["result"]
    # The entry lists no resource, and in code mode no prompt, and declares neither.
    prompts = {} if mode == "code" else {"prompts": {}}
    assert declared["capabilities"] == {"tools": {}, **prompts}
    assert _post(client, query, "skills/list", {}).json()["error"]["code"] == METHOD_NOT_FOUND
    # The same toolset without the plugin's profile is served.
    plain = _post(client, "toolset=coding", "initialize", DECLARES).json()["result"]
    assert plain["capabilities"]["extensions"] == {SKILLS_EXTENSION: {}}
    listed = _post(client, "toolset=coding", "skills/list", {}).json()["result"]["skills"]
    assert [s["uri"] for s in listed] == [MEMORY, CODE]


@pytest.mark.parametrize(
    ("method", "params"),
    [("skills/list", {}), ("skills/get", {"uri": MEMORY}), ("resources/read", {"uri": MEMORY})],
)
def test_a_skill_is_served_to_no_request_without_a_bearer(
    monkeypatch: pytest.MonkeyPatch, method: str, params: dict[str, Any]
) -> None:
    r = _post(_client(monkeypatch, mode="required"), "toolset=coding", method, params)
    assert r.status_code == 401, r.text
    assert "result" not in r.json()
