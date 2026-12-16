"""MCP transport — the skills extension (`io.modelcontextprotocol/skills`).

A client without a Loom plugin has the tools and the startup instructions, not the
skills that say how to use them. This module serves two of them as the extension
defines: `skills/list` and `skills/get` answer with each skill's frontmatter and the
digest and size of every file, and `resources/read` returns a file by its `skill://`
URI. The files and their manifest are generated from the Claude Code plugin's skills
(`scripts/codegen/served_skills.py`): product text, the same for every tenant.
`server.core.served_skills.shipped` reads them, for this module and for the catalog
operations (`skill.list`, `skill.get`).

Which connection is served what:
  • none, when `mcp_skills_enabled` is off, and on the Claude Code plugin's connection
    (its URL names the plugin profile): that client already has the plugin's skills;
  • a skill only where `tools/list` shows the tool it routes to, so a connection is
    never told to call a tool it does not list.

The extension is declared only in answer to a client that declares it, and a
connection served no skill answers these methods as the transport does without them,
so a client that does not know the extension sees no change. Leaf: it never imports
`server.transport.mcp`.
"""

from __future__ import annotations

from typing import Any

from server.core.served_skills import shipped
from server.transport.arg_check import quoted_name
from server.transport.mcp_config import (
    INVALID_PARAMS,
    LIST_TTL_MS,
    META_CLIENT_CAPABILITIES,
    _err,
    _ok,
    cache_hints,
)
from server.transport.mcp_schemas import names_plugin_profile
from server.transport.mcp_tools import listed_tool_names, lists_follow_code_scope

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"

# The tool each skill routes to. A connection that does not list it is not served the skill.
_ROUTES_TO = {"loom-memory": "loom_memory_set", "loom-code": "loom_code_search"}


def served(toolset: str | None, schema_profile: str | None) -> list[dict[str, Any]]:
    """The skill entries this connection is served. ``schema_profile`` is the URL's own
    value, with a plugin's mode folded in."""
    from server.settings import settings

    if not settings.mcp_skills_enabled:
        return []
    if names_plugin_profile(schema_profile):
        return []
    listed = listed_tool_names(toolset, schema_profile)
    return [e for e in shipped()[0] if _ROUTES_TO[e["frontmatter"]["name"]] in listed]


def _client_declares(params: dict[str, Any]) -> bool:
    """Whether the request's client capabilities name the extension: `initialize`
    carries them as `capabilities`, a 2026-07-28 request in its `_meta`."""
    meta = params.get("_meta")
    modern = meta.get(META_CLIENT_CAPABILITIES) if isinstance(meta, dict) else None
    for capabilities in (params.get("capabilities"), modern):
        extensions = capabilities.get("extensions") if isinstance(capabilities, dict) else None
        if isinstance(extensions, dict) and SKILLS_EXTENSION in extensions:
            return True
    return False


def declared(
    params: dict[str, Any], toolset: str | None, schema_profile: str | None
) -> dict[str, Any]:
    """What the server's capabilities gain in an `initialize` or `server/discover`
    answer: the extension, for a client that declares it on a connection served a
    skill. Nothing otherwise."""
    if _client_declares(params) and served(toolset, schema_profile):
        return {"extensions": {SKILLS_EXTENSION: {}}}
    return {}


def answer(
    method: str,
    req_id: Any,
    params: dict[str, Any],
    toolset: str | None,
    schema_profile: str | None,
) -> dict[str, Any] | None:
    """The answer to `skills/list`, `skills/get`, or a `resources/read` of a served
    skill's file. None on a connection served no skill and for a read of any other
    URI: the caller then answers as it does without skills."""
    entries = served(toolset, schema_profile)
    if not entries:
        return None
    # The served set follows the listing: private where that follows the request's
    # repository header, shared otherwise.
    scope = "private" if lists_follow_code_scope(toolset, schema_profile) else "public"
    hints = cache_hints(LIST_TTL_MS, scope)
    uri = params.get("uri")
    if method == "skills/list":
        return _ok(req_id, {"resultType": "complete", "skills": entries, **hints})
    if method == "skills/get":
        entry = next((e for e in entries if e["uri"] == uri), None)
        if entry is None:
            return _err(req_id, INVALID_PARAMS, f"No skill is served at {quoted_name(uri)}")
        return _ok(req_id, {"resultType": "complete", "skill": entry, **hints})
    if not isinstance(uri, str) or not any(
        r["uri"] == uri for e in entries for r in e["resources"]
    ):
        return None
    content = {"uri": uri, "mimeType": "text/markdown", "text": shipped()[1][uri]}
    return _ok(req_id, {"contents": [content], **hints})
