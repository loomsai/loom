"""Run Go retry regressions through a live Loom server and its private stores."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
from pathlib import Path

import httpx
import pytest

from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_go_retries_against_loom(control_plane_url, mint_test_token, ch_client, tmp_path):
    go = shutil.which("go")
    if go is None:
        pytest.skip("Go is not installed")
    org = unique_org("go-retry")
    rate_org = unique_org("go-retry-limit")
    token = mint_test_token(org=org)
    rate_token = mint_test_token(org=rate_org)
    admin = mint_test_token(org=rate_org, roles=["platform_admin"])
    limit = {"org": rate_org, "op_class": "memory.read"}
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {admin}"},
        timeout=30,
    ) as client:
        response = await client.post(
            "/v1/admin/ratelimit.set", json={**limit, "capacity": 1, "rate": 0}
        )
        response.raise_for_status()
        env = {
            **os.environ,
            "LOOM_GO_INTEGRATION_URL": control_plane_url,
            "LOOM_GO_INTEGRATION_ORG": org,
            "LOOM_GO_INTEGRATION_TOKEN": token,
            "LOOM_GO_RATE_LIMIT_ORG": rate_org,
            "LOOM_GO_RATE_LIMIT_TOKEN": rate_token,
        }
        log = tmp_path / "go-retries.log"
        try:
            await overrides_adopted()
            # Compile the scenario as a consumer importing only the public SDK.
            (tmp_path / "go.mod").write_text(
                "module example.test/loom-retry-consumer\n\ngo 1.22\n\n"
                "require github.com/ClickHouse/loom/sdk/go v0.0.0\n\n"
                f"replace github.com/ClickHouse/loom/sdk/go => {json.dumps(str(ROOT / 'sdk/go'))}\n"
            )
            shutil.copyfile(ROOT / "sdk/go/live_retry_test.go", tmp_path / "retry_test.go")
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
                    "^TestLoomRetry",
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
            assert text.count("--- PASS: TestLoomRetry") == 4, text
            assert "--- SKIP: TestLoomRetry" not in text, text

            async def versions():
                result = await asyncio.to_thread(
                    ch_client.query,
                    "SELECT memory_key, countDistinct(version) FROM loom.memory_versions "
                    "WHERE org = {org:String} AND startsWith(memory_key, 'go-retry/') "
                    "GROUP BY memory_key",
                    parameters={"org": org},
                )
                rows = result.result_rows
                return rows if len(rows) >= 2 else None

            rows = await eventually(versions, description="both replayed writes to be visible")
            assert len(rows) == 2 and all(row[1] == 1 for row in rows), rows
        finally:
            cleared = await client.post("/v1/admin/ratelimit.set", json={**limit, "clear": True})
            cleared.raise_for_status()
