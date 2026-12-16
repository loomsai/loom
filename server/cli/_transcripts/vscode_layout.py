"""Where VS Code and the editors built on it (Cursor) keep their per-user data, and which
folder a workspace storage folder belongs to."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import url2pathname

from server.cli._transcripts.model import ScanContext

# VS Code writes a drive's colon percent-encoded (`file:///c%3A/Users`), and Python 3.12's
# `url2pathname` on Windows finds a drive only by a literal `:`.
_ENCODED_DRIVE = re.compile(r"^/([A-Za-z])%3[Aa](?=/|$)")


def user_dir(ctx: ScanContext, product: str) -> Path:
    """`<config>/<product>/User`: `$XDG_CONFIG_HOME` (default `~/.config`) on Linux,
    `~/Library/Application Support` on macOS, `%APPDATA%` on Windows."""
    if ctx.platform == "darwin":
        base = ctx.home / "Library" / "Application Support"
    elif ctx.platform.startswith("win"):
        appdata = ctx.env.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else ctx.home / "AppData" / "Roaming"
    else:
        xdg = ctx.env.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg).expanduser() if xdg else ctx.home / ".config"
    return base / product / "User"


def _local(path: str) -> str:
    """The percent-encoded path of a `file:` URI as a local path."""
    return url2pathname(_ENCODED_DRIVE.sub(r"/\1:", path))


def uri_path(uri: str) -> str:
    """A `file:` URI as a local path. Another scheme (a remote window) is kept whole, so
    it never matches a folder on this machine."""
    parts = urlsplit(uri)
    if parts.scheme != "file":
        return uri
    host = "" if parts.netloc in ("", "localhost") else parts.netloc
    return _local(f"//{host}{parts.path}" if host else parts.path)


def path_of(value: object) -> str:
    """A folder as the editor stores it: a path, a URI, or URI components (`scheme`, and
    `fsPath` or `path`); "" when it is none of them. The components of another scheme (a
    remote window) give its URI, `external`, never the path on the remote machine."""
    if isinstance(value, str):
        return uri_path(value) if "://" in value else value.strip()
    if not isinstance(value, dict):
        return ""
    scheme, external = value.get("scheme"), value.get("external")
    if scheme not in (None, "file"):
        return external if isinstance(external, str) else ""
    fs_path, path = value.get("fsPath"), value.get("path")
    if isinstance(fs_path, str):
        return fs_path
    if scheme == "file" and isinstance(path, str):
        return _local(quote(path))  # `path` is decoded: a `%` in a folder name stays
    return ""


def workspace_folder(ws: Path) -> str:
    """The folder a `workspaceStorage/<id>` folder belongs to, from its `workspace.json`:
    the opened folder, or the folder of the opened `.code-workspace` file; "" unknown."""
    try:
        data = json.loads((ws / "workspace.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    if isinstance(data.get("folder"), str):
        return uri_path(data["folder"])
    if isinstance(data.get("workspace"), str):
        file = uri_path(data["workspace"])
        return file.rsplit("/", 1)[0] if "://" in file else str(Path(file).parent)
    return ""
