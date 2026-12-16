"""Run the Go client's session protection cases against a live Loom server that has
mirrored sources on."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
from pathlib import Path

import httpx
import pytest

from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_go_session_protection_against_loom(control_plane_url, mint_test_token, tmp_path):
    """A Go client that declares with a store writes and reads back; one that does not
    declare is refused. The test never turns mirrored sources on: the switch writes a
    durable row that refuses every later undeclared session-content call on that store."""
    go = shutil.which("go")
    if go is None:
        pytest.skip("Go is not installed")
    org = unique_org("go-protection")
    token = mint_test_token(org=org, namespaces=["notes"], roles=["writer"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as client:
        refused = await client.post(
            "/v1/conversation.append", json={}, headers={"Authorization": f"Bearer {token}"}
        )
    detail = refused.json().get("detail")
    code = detail.get("code") if isinstance(detail, dict) else ""
    if (refused.status_code, code) != (409, "SESSION_PROTECTION_REQUIRED"):
        pytest.skip("needs a server with LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED=true")
    env = {
        **os.environ,
        "LOOM_GO_PROTECTION_URL": control_plane_url,
        "LOOM_GO_PROTECTION_ORG": org,
        "LOOM_GO_PROTECTION_TOKEN": token,
    }
    # Compile the cases as a consumer importing only the public SDK.
    (tmp_path / "go.mod").write_text(
        "module example.test/loom-protection-consumer\n\ngo 1.22\n\n"
        "require github.com/ClickHouse/loom/sdk/go v0.0.0\n\n"
        f"replace github.com/ClickHouse/loom/sdk/go => {json.dumps(str(ROOT / 'sdk/go'))}\n"
    )
    shutil.copyfile(
        ROOT / "sdk/go/live_session_protection_test.go", tmp_path / "protection_test.go"
    )
    log = tmp_path / "go-protection.log"
    with log.open("wb") as output:
        process = await asyncio.create_subprocess_exec(
            go,
            "test",
            # Resolve dependencies for this newly created consumer module.
            "-mod=mod",
            "-race",
            "-count=1",
            "-timeout=90s",
            "-run",
            "^TestLoomSessionProtection",
            "-v",
            "./...",
            cwd=tmp_path,
            env=env,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=120)
        finally:
            # A compiler or test child can outlive the Go parent.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
    text = log.read_text()
    assert process.returncode == 0, text
    assert text.count("--- PASS: TestLoomSessionProtection") == 3, text
    assert "--- SKIP: TestLoomSessionProtection" not in text, text
