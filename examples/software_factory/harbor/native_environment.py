"""Native MCP configuration and credentials for isolated Harbor environments."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from .scopes import binding_for

PROXY_ENV = dict.fromkeys(
    ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"), ""
)
MCP_SCHEMA_PROFILES = ("standard", "compact")


def claude_code_options(solver: dict) -> dict[str, str]:
    """Use the same native options for every solver attempt."""
    options = {"version": solver["version"]}
    if "append_system_prompt" in solver:
        options["append_system_prompt"] = solver["append_system_prompt"]
    return options


def mcp_endpoint(url: str, schema_profile: str | None) -> str:
    endpoint = url.rstrip("/") + "/mcp?toolset=coding"
    if schema_profile is None:
        return endpoint
    if schema_profile not in MCP_SCHEMA_PROFILES:
        raise ValueError("Choose the standard or compact Loom MCP schema profile")
    return endpoint + "&schema_profile=" + schema_profile


def token_variable(order: int) -> str:
    return f"LOOM_ATTEMPT_TOKEN_{order}"


def agent_settings(protocol: dict, slot: dict) -> str:
    settings = '[agent]\nuser = "agent"\n'
    if slot["mode"] == "baseline":
        settings += 'network_mode = "no-network"\n'
    else:
        hostname = urlsplit(protocol["loom_url"]).hostname
        if not hostname:
            raise ValueError("Native MCP requires an explicit Loom hostname")
        settings += 'network_mode = "allowlist"\nallowed_hosts = ' + json.dumps([hostname]) + "\n"
    return settings


def plugin_env(protocol: dict, slot: dict) -> dict[str, str]:
    """The Loom plugin's settings for a corrections attempt. The plugin brings its own
    MCP entry, so the task declares none. No LOOM_SESSION_END_WAIT: Claude Code cuts a
    waiting SessionEnd hook off, and the detached sender is what the drain waits for."""
    binding = binding_for(protocol, slot)
    if not slot["plugin"]:
        return {}
    env = {
        "LOOM_BASE_URL": protocol["loom_url"],
        "LOOM_API_KEY": "${" + token_variable(slot["order"]) + "}",
        "LOOM_ORG": binding["org"],
        "LOOM_NAMESPACE": binding["memory_namespace"],
    }
    if not slot["session_memory"]:
        env["LOOM_SESSION_MEMORY"] = "off"
    return env


def mcp_settings(protocol: dict, slot: dict) -> str:
    binding = binding_for(protocol, slot)
    if slot["mode"] == "baseline" or protocol.get("study") == "corrections":
        return ""
    headers = {
        "Authorization": "Bearer ${" + token_variable(slot["order"]) + "}",
        "X-Loom-Code-Scope": binding["org"] + "/" + binding["code_namespace"],
        # The pinned egress proxy reuses closed upstream HTTP sockets after idle periods.
        "Connection": "close",
    }
    return (
        '\n[[environment.mcp_servers]]\nname = "loom"\ntransport = "streamable-http"\nurl = '
        + json.dumps(
            mcp_endpoint(protocol["loom_url"], protocol.get("loom_mcp", {}).get("schema_profile"))
        )
        + "\n[environment.mcp_servers.headers]\n"
        + "".join(
            json.dumps(name) + " = " + json.dumps(value) + "\n" for name, value in headers.items()
        )
    )


def load_credentials(protocol: dict) -> None:
    """Harbor resolves each server's header references and injects only those values."""
    for slot in protocol["schedule"]:
        binding = binding_for(protocol, slot)
        if slot["mode"] == "baseline":
            continue
        path = Path(binding["token_file"])
        if path.is_symlink() or not path.is_file():
            raise PermissionError("Attempt credential must be an owned regular file")
        value = path.read_text().strip()
        if not value:
            raise PermissionError("Attempt credential is empty")
        os.environ[token_variable(slot["order"])] = value
