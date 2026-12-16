"""Exercise Go upload, ingestion and binary/text downloads as an SDK consumer."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
from pathlib import Path

import pytest

from tests.fixtures.office_files import pdf
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_ingest_live import _work

ROOT = Path(__file__).resolve().parents[2]


async def _run_go(
    go: str, directory: Path, env: dict[str, str], selection: str, passes: int
) -> None:
    log = directory / f"{selection}.log"
    with log.open("wb") as output:
        process = await asyncio.create_subprocess_exec(
            go,
            "test",
            "-mod=mod",
            "-race",
            "-count=1",
            "-timeout=90s",
            "-run",
            selection,
            "-v",
            "./...",
            cwd=directory,
            env=env,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=120)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
    text = log.read_text()
    assert process.returncode == 0, text
    assert text.count("--- PASS: TestLoomFiles") == passes, text
    assert "--- SKIP: TestLoomFiles" not in text, text


@pytest.mark.usefixtures("reference_extractor", "require_fake_llm")
@pytest.mark.asyncio
async def test_go_files_against_loom(control_plane_url, mint_test_token, tmp_path):
    go = shutil.which("go")
    if go is None:
        pytest.skip("Go is not installed")
    org = unique_org("go-files")
    source = tmp_path / "manual.pdf"
    source.write_bytes(pdf(["Retention\nKeep raw events for 30 days."], []))
    job_file = tmp_path / "job.json"
    env = {
        **os.environ,
        "LOOM_GO_FILES_URL": control_plane_url,
        "LOOM_GO_FILES_ORG": org,
        "LOOM_GO_FILES_TOKEN": mint_test_token(org=org, namespaces=["docs"]),
        "LOOM_GO_FILES_WRONG_SCOPE": mint_test_token(org=org, namespaces=["other"]),
        "LOOM_GO_FILES_VIEWER": mint_test_token(org=org, namespaces=["docs"], roles=["viewer"]),
        "LOOM_GO_FILES_INPUT": str(source),
        "LOOM_GO_FILES_JOB_FILE": str(job_file),
    }
    (tmp_path / "go.mod").write_text(
        "module example.test/loom-file-consumer\n\ngo 1.22\n\n"
        "require github.com/ClickHouse/loom/sdk/go v0.0.0\n\n"
        f"replace github.com/ClickHouse/loom/sdk/go => {json.dumps(str(ROOT / 'sdk/go'))}\n"
    )
    shutil.copyfile(ROOT / "sdk/go/live_files_test.go", tmp_path / "files_test.go")
    await _run_go(go, tmp_path, env, "^TestLoomFilesUpload$", 1)
    job = json.loads(job_file.read_text())
    assert await _work(org, "docs", job["ingestion_id"]) == "ready"
    await _run_go(go, tmp_path, env, "^TestLoomFiles(ReadBack|TextAndAuth)$", 2)
