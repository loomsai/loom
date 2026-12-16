"""An upload's peak memory stays within UPLOAD_PEAK_FACTOR (`server.core.admission`),
against a ClickHouse server and on chDB, whose engine shares the server's process. Measured
on the resident high-water mark of a fresh process (`_upload_peak`); tracemalloc cannot see
the engine's allocations, and over-counts a buffer the ClickHouse client reserves and never
touches."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from server.core import admission

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/status")

ROOT = Path(__file__).resolve().parents[2]
SIZE_MIB = 64


def _growth(env: dict[str, str], org: str) -> float:
    done = subprocess.run(
        [sys.executable, "-m", "tests.integration._upload_peak", org, str(SIZE_MIB)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), **env},
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return float(done.stdout.strip().splitlines()[-1])


def test_an_upload_to_a_clickhouse_server_peaks_within_its_factor() -> None:
    if not os.environ.get("LOOM_CH_HOST") or os.environ.get("LOOM_IT_LITE"):
        pytest.skip("needs a ClickHouse server (LOOM_CH_HOST)")
    from tests.integration._resources import unique_org

    growth = _growth({"LOOM_DOCUMENT_OBJECT_STORE": "clickhouse"}, unique_org("upload-peak"))
    assert growth <= admission.UPLOAD_PEAK_FACTOR, growth


def test_an_upload_on_chdb_peaks_within_its_factor(tmp_path: Path) -> None:
    if importlib.util.find_spec("chdb") is None:
        pytest.skip("chdb is not installed (Loom Lite's engine)")
    env = {
        "LOOM_STORAGE": "chdb",
        "LOOM_CHDB_PATH": str(tmp_path / "chdb"),
        "LOOM_DOCUMENT_OBJECT_STORE": "clickhouse",
        "LOOM_CH_DATABASE": "loom",
    }
    growth = _growth(env, "it-upload-peak-lite")
    assert growth <= admission.UPLOAD_PEAK_FACTOR, growth
