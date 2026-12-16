"""What `loom install` (`server.cli.install`) and its code hook half
(`server.cli.install_hooks`) both use: where each client keeps its MCP config, the
record-sessions question, ~/.loom/config.json, and the JSON-with-comments check.
`install` imports `install_hooks`, and both import this module, so `install_hooks`
never imports `install`.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from server.cli._client import server_shown
from server.cli._paths import write_private
from server.code.domain.clients import HOOK_CLIENTS
from server.identity.app.token_clients import CONFIG_PATHS

# Claude Code keeps its MCP servers in ~/.claude.json through `claude mcp add`
# (_install_claude_code_mcp), so for it the path is only a probe: ~/.claude exists once
# it has run.
_CLAUDE_CODE_PROBE = {
    "darwin": "~/.claude/settings.json",
    "linux": "~/.claude/settings.json",
    "win32": "%USERPROFILE%\\.claude\\settings.json",
}
# Kiro's IDE and CLI read one user-level file; its entry is the default `mcpServers`
# shape (`url` + `headers`). The token mint's table has no row for it.
_KIRO_CONFIG = {
    "darwin": "~/.kiro/settings/mcp.json",
    "linux": "~/.kiro/settings/mcp.json",
    "win32": "%USERPROFILE%\\.kiro\\settings\\mcp.json",
}
# GitHub Copilot CLI's user MCP file; $COPILOT_HOME moves the whole directory
# (resolve_install_path). The token mint's table has no row for it either.
_COPILOT_CONFIG = {
    "darwin": "~/.copilot/mcp-config.json",
    "linux": "~/.copilot/mcp-config.json",
    "win32": "%USERPROFILE%\\.copilot\\mcp-config.json",
}
# Per-client config file: the token mint's table, so its `clients` and `loom install`
# name the same files, plus the `kiro` and `copilot` rows, which only `loom install` has.
INSTALL_CLIENTS: dict[str, dict[str, str]] = {
    **CONFIG_PATHS,
    "claude-code": _CLAUDE_CODE_PROBE,
    "kiro": _KIRO_CONFIG,
    "copilot": _COPILOT_CONFIG,
}

_RECORD_SESSIONS_SCOPE = (
    "Applies only to a namespace that is yours alone; a shared namespace's recording is its "
    "admin's switch. Turn it off any time on the Conversations page, or ask your agent to "
    "stop recording."
)
# The one install question, `record_sessions`: the Claude Code plugin's option shows the
# same words (`test_cli_install.py` holds them equal).
RECORD_SESSIONS_COPY = (
    "Off: Loom still keeps the prompts and replies it learns memories from (secrets removed, "
    "no tool output), and you and your agent can search them by words. On: Loom also keeps "
    "every turn as it happens, with titles, on the Conversations page, searchable by meaning. "
    + _RECORD_SESSIONS_SCOPE
)
# The same question for Cursor, whose plugin has no capture hooks: off, Loom keeps nothing of
# its conversations.
CURSOR_RECORD_SESSIONS_COPY = (
    "Off: Loom keeps nothing of Cursor's conversations. On: Loom keeps each conversation's "
    "turns when its session ends, with titles, on the Conversations page, searchable by "
    "meaning. " + _RECORD_SESSIONS_SCOPE
)
# The capture `loom install` sets up itself, in the order a run reaches it, with the copy of
# its record-sessions question.
_CAPTURE_COPY = {"codex": RECORD_SESSIONS_COPY, "cursor": CURSOR_RECORD_SESSIONS_COPY}


def resolve_install_path(client: str) -> Path:
    """Map (client, current OS) → expanded config file path."""
    if client == "opencode":
        return _opencode_config_path()
    if client == "copilot" and os.environ.get("COPILOT_HOME"):
        return Path(os.environ["COPILOT_HOME"]) / "mcp-config.json"
    spec = INSTALL_CLIENTS[client]
    osname = sys.platform
    # Unknown platforms fall back to the linux convention.
    key = "darwin" if osname == "darwin" else "win32" if osname == "win32" else "linux"
    raw = spec[key]
    # Expand both ~ (home) and %ENV% (Windows) forms regardless of host OS.
    raw = os.path.expanduser(raw)
    raw = os.path.expandvars(raw)
    return Path(raw)


# The files OpenCode's `mcp add --global` looks for in its config directory, in its
# order; with none there it creates the first.
_OPENCODE_CONFIG_NAMES = (
    "opencode.json",
    "opencode.jsonc",
    os.path.join(".opencode", "opencode.json"),
    os.path.join(".opencode", "opencode.jsonc"),
)


def opencode_config_dir() -> Path:
    """OpenCode's global config directory: $OPENCODE_CONFIG_DIR, else
    $XDG_CONFIG_HOME/opencode, else ~/.config/opencode (Windows too)."""
    return Path(
        os.environ.get("OPENCODE_CONFIG_DIR")
        or os.path.join(
            os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"),
            "opencode",
        )
    )


def _opencode_config_path() -> Path:
    """OpenCode's global config file: the first of `_OPENCODE_CONFIG_NAMES` in its config
    directory that exists, or opencode.json when none does."""
    directory = opencode_config_dir()
    for name in _OPENCODE_CONFIG_NAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return directory / _OPENCODE_CONFIG_NAMES[0]


class RecordSessions:
    """One `loom install` run's `record_sessions` answer for the capture it sets up itself:
    Codex's, which has no plugin options, and Cursor's, which has no plugin hooks. The flag
    answers it; else the first of `clients` with no stored answer asks on a terminal, once a
    run. That answer is also every later client's, so the question shows each one's copy."""

    def __init__(self, flag: bool | None, clients: Sequence[str]) -> None:
        self.flag = flag
        self.clients = [c for c in _CAPTURE_COPY if c in clients]

    def answer(self, client: str, stored: object = None, *, dry_run: bool) -> bool | None:
        """`client`'s answer; None (nothing written) with no flag and no terminal, or when
        `client` has an answer stored (`stored`), which a re-run to refresh the token keeps
        without asking."""
        if self.flag is not None:
            return self.flag
        if isinstance(stored, bool) or dry_run or not sys.stdin.isatty():
            return None
        applies = self.clients[self.clients.index(client) :]
        copy = _CAPTURE_COPY[client]
        if len(applies) > 1:
            labels = {c: HOOK_CLIENTS[c].label for c in applies}
            copy = f"The answer applies to {' and '.join(labels.values())}.\n" + "\n".join(
                f"{labels[c]}: {_CAPTURE_COPY[c]}" for c in applies
            )
        print(f"\nKeep full session transcripts (record_sessions, off by default)\n{copy}")
        try:
            reply = input("Keep full session transcripts? [y/N] ")
        except EOFError:
            return None
        self.flag = reply.strip().lower() in {"y", "yes"}
        return self.flag


def print_dry_run(path: Path, changes: dict[str, Any]) -> None:
    """The preview of a config write: the keys this command sets, the token
    shown as `<token>`, never the whole merged file — it holds this token and
    whatever other credentials the file already carries (other servers'
    headers, provider keys in an `env` block), and this lands in terminals and
    logs."""
    print(f"would write to: {path}")
    print(json.dumps(changes, indent=2))
    print("  (every other key in the file is kept as it is)")


def write_loom_config(
    server_url: str,
    token: str,
    *,
    label: str,
    dry_run: bool,
    record_sessions: RecordSessions | None = None,
) -> bool:
    """Write url + token into ~/.loom/config.json, the file the hooks of both coding-agent
    plugins and the code hook read when LOOM_BASE_URL / LOOM_API_KEY are not exported (0600,
    merging what exists), and Codex's `record_sessions` answer when `record_sessions` gives
    one. The file is written, and the line printed, only when its bytes change; a file that
    already holds them is made owner-only when it is not. False, with an `ERROR (<label>)`
    line, when the file cannot be read as a JSON object."""
    path = Path(os.path.expanduser("~/.loom/config.json"))
    existing: dict[str, Any] = {}
    before = ""
    if path.exists():
        try:
            before = path.read_text(encoding="utf-8")
            existing = json.loads(before)
        except (OSError, ValueError) as e:  # ValueError: not UTF-8, or not JSON
            print(
                f"ERROR ({label}): could not read {path} as JSON ({e}); nothing was written there.",
                file=sys.stderr,
            )
            return False
        if not isinstance(existing, dict):
            print(
                f"ERROR ({label}): {path} top level is not a JSON object; nothing was written "
                "there.",
                file=sys.stderr,
            )
            return False
    existing["url"] = server_url.rstrip("/")
    existing["token"] = token
    # What a dry run prints: no token, and no credential of the address.
    changes: dict[str, Any] = {"url": server_shown(existing["url"]), "token": "<token>"}
    answer = (
        record_sessions.answer("codex", existing.get("record_sessions"), dry_run=dry_run)
        if record_sessions
        else None
    )
    if answer is not None:
        existing["record_sessions"] = changes["record_sessions"] = answer
    rendered = json.dumps(existing, indent=2) + "\n"
    if dry_run:
        print_dry_run(path, changes)
    elif rendered != before:
        write_private(path, rendered)
        print(f"✓ {label}: wrote {' + '.join(changes)} → {path} (0600)")
    elif sys.platform != "win32" and path.stat().st_mode & 0o077:
        # Windows reports the owner's bits as group and other too, and chmod there sets
        # only the read-only flag.
        os.chmod(path, 0o600)
        print(f"✓ {label}: made {path} owner-only (0600)")
    return True


def has_json_comments(text: str) -> bool:
    """True when `text` holds a `//` or `/* */` comment outside a string: JSON with
    comments, which some clients (Gemini CLI) read and `json` refuses."""
    in_string = escaped = False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "/" and text[i + 1 : i + 2] in ("/", "*"):
            return True
    return False
