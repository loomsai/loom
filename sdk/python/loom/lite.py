"""Loom Lite for an application on this machine: `start()` returns the URL of the Loom
Lite serving a data directory, starting one when none is, for `Agent(base_url=...)`.

    from loom import Agent, lite

    async with Agent(namespace="my-app", base_url=lite.start()) as agent:
        ...

Lite runs as its own program (`clickhouse-loom-lite`, from PATH, or through `uvx` at
this SDK's version, the newest for a candidate SDK), so its pinned dependencies never
meet the application's. It outlives the application: the next `start()` on the same
directory finds it through the file it keeps there while it runs, and `loom lite` in a
terminal finds it too.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from loom._version import __version__

DEFAULT_PATH = "~/.loom/lite"
# What Loom Lite keeps in its data directory while it serves:
# {"pid", "server_pid", "port", "url"}.
RUNNING_FILE = "lite.json"
LOG_FILE = "lite.log"
# The interpreters Lite's pinned wheels are built and tested for.
PYTHON = ">=3.12,<3.14"
_POLL_S = 0.25


def _get(url: str) -> tuple[int, Any]:
    """(status, JSON body) of a GET, a 503 included; (0, None) when nothing answers."""
    try:
        with urllib.request.urlopen(url, timeout=2) as answer:
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, None
    except (OSError, ValueError):
        return 0, None


def _named(data: Path) -> str | None:
    """The URL of the Loom Lite server `data`'s running file names, when the process
    answering there is that server."""
    try:
        known = json.loads((data / RUNNING_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(known, dict) or not isinstance(known.get("server_pid"), int):
        return None
    url = str(known.get("url", ""))
    if not url:
        return None
    _, body = _get(f"{url}/v1/health")
    instance = str(body.get("instance", "")) if isinstance(body, dict) else ""
    return url if instance.rpartition(":")[2] == str(known["server_pid"]) else None


def _failing(url: str) -> list[str] | None:
    """None when the server at `url` serves (`/v1/health/ready` answers 200), else
    the required checks it fails."""
    status, body = _get(f"{url}/v1/health/ready")
    if status == 200:
        return None
    failing = body.get("failing") if isinstance(body, dict) else None
    return [str(f) for f in failing] if isinstance(failing, list) else []


def _lite_release(version: str) -> str:
    """The Lite package `uvx` runs for an SDK at `version`: that release, or for a
    candidate (`1.5.0rc1`), for which no Lite is published, the newest one."""
    final = version.replace(".", "").isdigit()
    # @latest: a bare name reuses whatever Lite uvx cached.
    return f"clickhouse-loom-lite=={version}" if final else "clickhouse-loom-lite@latest"


def command() -> list[str]:
    """How to run Loom Lite here: the installed `clickhouse-loom-lite`, else `uvx` with
    the Lite `_lite_release` names, on an interpreter it supports."""
    if installed := shutil.which("clickhouse-loom-lite"):
        return [installed]
    if uvx := shutil.which("uvx"):
        return [uvx, "--python", PYTHON, _lite_release(__version__)]
    raise FileNotFoundError(
        "Loom Lite is not installed: `pipx install --python 3.13 clickhouse-loom-lite`, or "
        "install uv (https://docs.astral.sh/uv/) to run it through uvx"
    )


def start(
    path: str | os.PathLike[str] | None = None, *, port: int = 7777, timeout_s: float = 600.0
) -> str:
    """The URL of Loom Lite on the data directory `path` (default: the environment's
    `LOOM_CHDB_PATH`, else `~/.loom/lite`; Loom Lite reads that directory's `loom.env`,
    not the application's `.env`): the one already serving there, else one started on
    `port` and waited
    for (a first start downloads the local embedding model and applies the schema).
    Raises RuntimeError when it exits instead, with its log named, and TimeoutError
    past `timeout_s`, with the checks it still failed."""
    data = Path(path or os.environ.get("LOOM_CHDB_PATH") or DEFAULT_PATH).expanduser().resolve()
    log = data / LOG_FILE
    proc: subprocess.Popen[bytes] | None = None
    failing: list[str] | None = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        url = _named(data)
        if url is not None and (failing := _failing(url)) is None:
            return url
        if url is None and proc is None:
            data.mkdir(mode=0o700, parents=True, exist_ok=True)
            with log.open("ab") as out:
                proc = subprocess.Popen(
                    [*command(), "--path", str(data), "--port", str(port)],
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=out,
                    start_new_session=True,  # not stopped with the application's terminal
                )
        elif url is None and proc is not None and proc.poll() is not None:
            if _named(data):  # another start on this directory won
                continue
            raise RuntimeError(
                f"Loom Lite exited with {proc.returncode} without serving {data}; {log} says "
                f"why (Lite could not be installed, or port {port} is taken)"
            )
        time.sleep(_POLL_S)
    waiting = f" (failing: {', '.join(failing)})" if failing else ""
    raise TimeoutError(f"Loom Lite did not serve {data} within {timeout_s:g} s{waiting}; see {log}")
