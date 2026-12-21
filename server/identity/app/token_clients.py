"""The MCP client setups a new token is handed with (`me_service_accounts.create`):
one config entry per supported client, built from the token and the server's MCP URL."""

from __future__ import annotations

import re
from collections.abc import Iterable

from server.code.domain.units import LARGE_REPLY_TOOLS

# stdio-only clients need the `mcp-remote` npx shim to reach a remote HTTP MCP server;
# the rest speak remote MCP natively (URL + headers, with `type: "http"` for
# claude-code / vscode). When a client gains native HTTP support, drop it from here.
_STDIO_VIA_NPX = {"claude-desktop", "cline"}

# Coding agents mount the `coding` toolset, on the URL, as the dashboard's snippets do
# (frontend/src/lib/clients.ts CODING_TOOLSET_CLIENTS) and `loom install` does.
CODING_CLIENTS = frozenset({"claude-code", "codex", "cursor", "gemini", "opencode"})
CODING_TOOLSET = "coding"


# Where each client keeps its MCP config, per platform. `loom install` writes the same
# files (server/cli/install.py).
CONFIG_PATHS = {
    "claude-desktop": {
        "darwin": "~/Library/Application Support/Claude/claude_desktop_config.json",
        "linux": "~/.config/Claude/claude_desktop_config.json",
        "win32": "%APPDATA%\\Claude\\claude_desktop_config.json",
    },
    "claude-code": {
        "darwin": "~/.claude.json",
        "linux": "~/.claude.json",
        "win32": "%USERPROFILE%\\.claude.json",
    },
    "codex": {
        "darwin": "~/.codex/config.toml",
        "linux": "~/.codex/config.toml",
        "win32": "%USERPROFILE%\\.codex\\config.toml",
    },
    "cursor": {
        "darwin": "~/.cursor/mcp.json",
        "linux": "~/.cursor/mcp.json",
        "win32": "%USERPROFILE%\\.cursor\\mcp.json",
    },
    "vscode": {
        "darwin": "~/Library/Application Support/Code/User/mcp.json",
        "linux": "~/.config/Code/User/mcp.json",
        "win32": "%APPDATA%\\Code\\User\\mcp.json",
    },
    "cline": {
        "darwin": "~/Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json",  # noqa: E501
        "linux": "~/.config/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json",  # noqa: E501
        "win32": "%APPDATA%\\Code\\User\\globalStorage\\saoudrizwan.claude-dev\\settings\\cline_mcp_settings.json",  # noqa: E501
    },
    "windsurf": {
        "darwin": "~/.codeium/windsurf/mcp_config.json",
        "linux": "~/.codeium/windsurf/mcp_config.json",
        "win32": "%USERPROFILE%\\.codeium\\windsurf\\mcp_config.json",
    },
    # Windsurf is now Devin Desktop; its user MCP file is ~/.config/devin/mcp_config.json
    # (docs.devin.ai/desktop/cascade/mcp, scope "User"). The Devin CLI reads the same file.
    # The Windows location is inferred from the CLI's %APPDATA%\devin config directory.
    "devin": {
        "darwin": "~/.config/devin/mcp_config.json",
        "linux": "~/.config/devin/mcp_config.json",
        "win32": "%APPDATA%\\devin\\mcp_config.json",
    },
    "zed": {
        "darwin": "~/.config/zed/settings.json",
        "linux": "~/.config/zed/settings.json",
        "win32": "%APPDATA%\\Zed\\settings.json",
    },
    "gemini": {
        "darwin": "~/.gemini/settings.json",
        "linux": "~/.gemini/settings.json",
        "win32": "%USERPROFILE%\\.gemini\\settings.json",
    },
    # OpenCode roots its global config at $XDG_CONFIG_HOME, else ~/.config, on every
    # platform (Windows too), and reads opencode.json or opencode.jsonc there.
    "opencode": {
        "darwin": "~/.config/opencode/opencode.json",
        "linux": "~/.config/opencode/opencode.json",
        "win32": "%USERPROFILE%\\.config\\opencode\\opencode.json",
    },
}


# The MCP clients a new token comes with a setup for, one per row of the table above
# (frontend/src/lib/clients.ts mirrors the list).
MCP_CLIENTS = tuple(CONFIG_PATHS)

# The config file's key for its MCP servers; every other client uses "mcpServers".
_CONFIG_KEYS = {"vscode": "servers", "zed": "context_servers", "codex": "mcp_servers"}


# OpenCode 2.x keeps its servers one level down, under `mcp.servers`.
_NESTED_CONFIG_KEYS = {"opencode": ("mcp", "servers")}


def config_key(client: str) -> str:
    """The config's top-level key for its MCP servers (`mcp` for OpenCode, whose
    servers sit under `mcp.servers`: see config_path_keys)."""
    return config_path_keys(client)[0]


def config_path_keys(client: str) -> tuple[str, ...]:
    """The keys from the config's root to the object that holds its MCP servers."""
    return _NESTED_CONFIG_KEYS.get(client) or (_CONFIG_KEYS.get(client, "mcpServers"),)


# Codex reads the bearer for a streamable-HTTP server from the environment variable its
# entry names (`bearer_token_env_var`), so the token never sits in config.toml.
# LOOM_API_KEY is the name the hooks already read.
CODEX_TOKEN_ENV = "LOOM_API_KEY"

# Codex cuts an MCP tool's output to the model's default budget unless the tool's
# table sets `output_token_limit`; the tools whose replies run to `mcp_reply_max_chars`
# (about 17,000 estimated tokens at its default) get room for a whole reply. The config
# is written on the client, which does not know the server's setting: the setting's
# description names this limit.
CODEX_OUTPUT_TOKEN_LIMIT = 25_000  # not a setting: it follows mcp_reply_max_chars's default


def codex_tool_limits() -> dict[str, dict[str, int]]:
    """The `tools` table of Codex's `loom` server entry, as data."""
    return {tool: {"output_token_limit": CODEX_OUTPUT_TOKEN_LIMIT} for tool in LARGE_REPLY_TOOLS}


def codex_tool_tables(name: str, tools: Iterable[str] = LARGE_REPLY_TOOLS) -> str:
    """The `[mcp_servers.<name>.tools.<tool>]` tables, each after a blank line."""
    return "".join(
        f"\n[mcp_servers.{name}.tools.{tool}]\noutput_token_limit = {CODEX_OUTPUT_TOKEN_LIMIT}\n"
        for tool in tools
    )


def codex_config_toml(*, name: str, url: str) -> str:
    """Codex's entry for `url` as config.toml text, for a hand edit; the bearer comes
    from CODEX_TOKEN_ENV, so the token never sits in the file."""
    server = f'[mcp_servers.{name}]\nurl = "{url}"\nbearer_token_env_var = "{CODEX_TOKEN_ENV}"\n'
    return server + codex_tool_tables(name)


def _coding_url(mcp_url: str) -> str:
    # The dashboard's withToolset, kept alike for the fixture: a URL that already names a
    # toolset keeps it; otherwise toolset=coding is appended.
    if re.search(r"[?&]toolset=", mcp_url):
        return mcp_url
    return f"{mcp_url}{'&' if '?' in mcp_url else '?'}toolset={CODING_TOOLSET}"


def mcp_entry(client: str, url: str, minted: str) -> dict[str, object]:
    """The `loom` entry a client's MCP config holds for `url`: the `mcp-remote` bridge
    for a stdio client, the bearer's env var for Codex, `httpUrl` for Gemini CLI (its
    streamable-HTTP key; `url` means SSE there), else the URL and its header."""
    if client == "gemini":
        return {"httpUrl": url, "headers": {"Authorization": f"Bearer {minted}"}}
    if client == "opencode":
        # What `opencode mcp add --url … --header …` writes: a remote server and its header.
        return {"type": "remote", "url": url, "headers": {"Authorization": f"Bearer {minted}"}}
    if client == "codex":
        return {"url": url, "bearer_token_env_var": CODEX_TOKEN_ENV, "tools": codex_tool_limits()}
    if client in _STDIO_VIA_NPX:
        header = f"Authorization: Bearer {minted}"
        return {
            "command": "npx",
            "args": ["-y", "mcp-remote", url, "--allow-http", "--header", header],
        }
    entry: dict[str, object] = {"url": url, "headers": {"Authorization": f"Bearer {minted}"}}
    if client in {"claude-code", "vscode"}:
        entry["type"] = "http"
    return entry


def client_config(client: str, mcp_url: str, minted: str) -> dict[str, object]:
    """One MCP client's setup for a token: the config-file key and entry (coding agents
    on the `coding` toolset), the file's own text when it is not JSON, the one-line
    registration command, the variables to export before the client starts, and the
    file's path per platform."""
    url = _coding_url(mcp_url) if client in CODING_CLIENTS else mcp_url
    toml, command, env = "", "", {}
    if client == "codex":
        toml = codex_config_toml(name="loom", url=url)
        command = f'codex mcp add loom --url "{url}" --bearer-token-env-var {CODEX_TOKEN_ENV}'
        env = {CODEX_TOKEN_ENV: minted}
    elif client == "claude-code":
        # User scope, kept in ~/.claude.json; the dashboard prints the same line.
        header = f"Authorization: Bearer {minted}"
        command = f'claude mcp add --transport http loom "{url}" -H "{header}" -s user'
    keys = config_path_keys(client)
    config: dict[str, object] = {"loom": mcp_entry(client, url, minted)}
    for key in reversed(keys):
        config = {key: config}
    return {
        "config_key": keys[0],
        "config": config,
        "config_toml": toml,
        "command": command,
        "env": env,
        "config_path": CONFIG_PATHS[client],
    }


def client_configs(mcp_url: str, minted: str) -> dict[str, dict[str, object]]:
    """Every supported client's setup for the token `minted`, keyed by client."""
    return {client: client_config(client, mcp_url, minted) for client in MCP_CLIENTS}
