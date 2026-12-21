"""Loom Lite from an installed `clickhouse-loom-lite`, as an application starts it: the
Python SDK's `loom.lite.start` runs it on a fresh data directory, then a memory is
written and found, a Word file is ingested through the bundled extractor, the
dashboard is served, and the supervisor stops cleanly. Then the backup and
restore of docs/operations/backup-and-recovery.md#loom-lite: the stopped directory is
copied, `--restore-cleanup` runs on the copy (a dry run, then `--apply`), and the copy,
started with its workers off on another port, serves the same memory and the Word
file's original. Last, two ephemeral Lites (`loom.lite.ephemeral`) run side by side
under a home directory and a temporary directory of their own: neither holds what the
other was told, and once stopped they leave no directory there.

    uv run --no-project --with ./sdk/python python scripts/gates/lite_smoke.py <data dir>

`clickhouse-loom-lite` must be on PATH; the shell's LOOM_* settings reach it.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch

from loom import Agent, lite

DOCUMENT = Path(__file__).resolve().parents[2] / "bench/docparse/corpus/office_0.docx"
# The org of Lite's one user (settings.self_signup_org), which an upload names itself.
ORG = os.environ.get("LOOM_SELF_SIGNUP_ORG", "dev")
PORT = int(os.environ.get("LITE_SMOKE_PORT", "7777"))
# The cleanup refuses while a worker's last pass is within two lease terms
# (LOOM_SUPERVISOR_LEASE_TTL_S, 30 s by default) of the stop.
RECENT_PASS_S = 2 * int(os.environ.get("LOOM_SUPERVISOR_LEASE_TTL_S", "30")) + 30


def _agent(url: str) -> Agent:
    return Agent(org=ORG, namespace="lite-smoke", agent="smoke", base_url=url)


async def exercise(url: str) -> str:
    """Write and find a memory, ingest the Word file; the ingestion's id."""
    async with _agent(url) as agent:
        await agent.memory.set("deploy_window", "Deploys run on Tuesday and Thursday only.")
        hits = await agent.memory.search("which days do deploys run")
        assert [h.memory_key for h in hits][:1] == ["deploy_window"], hits
        status = await agent.knowledge.ingest_file(DOCUMENT, timeout_s=300)
        assert status["state"] == "ready", status
        return str(status["ingestion_id"])


async def exercise_copy(url: str, ingestion_id: str) -> None:
    """The copy finds the memory, knows the ingestion and returns the original."""
    async with _agent(url) as agent:
        hits = await agent.memory.search("which days do deploys run")
        assert [h.memory_key for h in hits][:1] == ["deploy_window"], hits
        status = await agent.knowledge.ingest_status(ingestion_id)
        assert status["found"] and status["state"] == "ready", status
        original = await agent.knowledge.download(f"file://{DOCUMENT}")
        assert original == DOCUMENT.read_bytes(), "the copy lost the stored original"


async def exercise_pair(first: str, second: str) -> None:
    """Each of two Lites finds the memory written to it, and not the other's."""
    async with _agent(first) as one, _agent(second) as two:
        await one.memory.set("harbour_rule", "Boats leave the harbour before the tide turns.")
        await two.memory.set("orchard_rule", "Apples in the orchard are picked in October.")
        own = [h.memory_key for h in await one.memory.search("when do boats leave the harbour")]
        assert own[:1] == ["harbour_rule"] and "orchard_rule" not in own, own
        other = [h.memory_key for h in await two.memory.search("when do boats leave the harbour")]
        assert "harbour_rule" not in other, other


def ephemeral_pair() -> None:
    """Two ephemeral Lites side by side. Their temporary directories go under a directory
    of this run's, and on Linux and macOS their home is another, with the embedding model
    read from where the first start left it; both must be empty once the two stopped."""
    models = os.environ.get("LOOM_LOCAL_EMBEDDING_MODEL_DIR") or "~/.loom/models"
    with tempfile.TemporaryDirectory() as scratch:
        home, tmp = Path(scratch, "home"), Path(scratch, "tmp")
        home.mkdir()
        tmp.mkdir()
        own = {"TMPDIR": str(tmp), "LOOM_LOCAL_EMBEDDING_MODEL_DIR": str(Path(models).expanduser())}
        if sys.platform != "win32":
            own["HOME"] = str(home)
        # For the block alone. The two Lites inherit the environment. This process has
        # already settled on its temporary directory, so the one `loom.lite` makes for
        # each start goes under `tmp` only once `tempfile.tempdir` names it.
        with (
            patch.dict(os.environ, own),
            patch.object(tempfile, "tempdir", str(tmp)),
            lite.ephemeral() as first,
            lite.ephemeral() as second,
        ):
            assert first != second, f"both ephemeral instances serve {first}"
            asyncio.run(exercise_pair(first, second))
        left = sorted(p.relative_to(scratch).as_posix() for d in (home, tmp) for p in d.iterdir())
        assert not left, f"the ephemeral instances left {left}"


def stop(data: Path) -> None:
    """Ask the supervisor to drain both children, then wait for its running file to go."""
    running = data / lite.RUNNING_FILE
    if sys.platform == "win32":
        # SIGTERM on Windows would kill the supervisor without draining its children.
        (data / "lite.stop").touch()
    else:
        os.kill(json.loads(running.read_text())["pid"], signal.SIGTERM)
    deadline = time.monotonic() + 60
    while running.exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    assert not running.exists(), "Loom Lite did not stop within 60 s"


def restore_cleanup(data: Path, *flags: str) -> None:
    """`--restore-cleanup` on `data`, again every 5 s while it refuses a recent pass."""
    argv = [*lite.command(), "--path", str(data), "--restore-cleanup", *flags]
    deadline = time.monotonic() + RECENT_PASS_S
    while True:
        done = subprocess.run(argv, capture_output=True, encoding="utf-8", check=False)
        print(done.stdout + done.stderr, end="")
        if done.returncode == 0:
            return
        recent = "a worker reported a recent pass" in done.stderr
        assert recent and time.monotonic() < deadline, f"{argv} exited {done.returncode}"
        time.sleep(5)


def main(data: Path) -> None:
    started = time.monotonic()
    url = lite.start(data, port=PORT)
    print(f"Loom Lite served {data} at {url} after {time.monotonic() - started:.0f} s")
    try:
        ingestion_id = asyncio.run(exercise(url))
        with urllib.request.urlopen(f"{url}/", timeout=10) as page:
            assert page.status == 200 and b'<div id="root"' in page.read()
    finally:
        stop(data)
    print("Loom Lite: memory written and found, a document ingested, the dashboard served")

    copy = data.with_name(f"{data.name}-restored")
    copy.mkdir(mode=0o700)  # On Windows the copied files inherit access from this directory.
    if sys.platform == "win32":
        # A directory link copied before its target exists can become a file link.
        tool = Path(os.environ["SystemRoot"]) / "System32" / "robocopy.exe"
        done = subprocess.run(
            [tool, data, copy, "/E", "/SL", "/SJ", "/R:1", "/W:1", "/NFL", "/NDL"], check=False
        )
        assert done.returncode == 1, f"robocopy to a fresh directory returned {done.returncode}"
    else:
        shutil.copytree(data, copy, symlinks=True, dirs_exist_ok=True)
    restore_cleanup(copy)
    restore_cleanup(copy, "--apply")
    # Workers off for the copy alone (the re-issue pass of the restore).
    with patch.dict(os.environ, {"LOOM_BACKGROUND_WORKERS": "off"}):
        url = lite.start(copy, port=PORT + 1)
    try:
        asyncio.run(exercise_copy(url, ingestion_id))
    finally:
        stop(copy)
    print("Loom Lite: a stopped, copied and cleaned directory serves the same memory and file")

    ephemeral_pair()
    print("Loom Lite: two ephemeral instances kept their memories apart and left no directory")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
