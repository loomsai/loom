"""A one-server deployment changing its embedding model through the environment."""

from __future__ import annotations

import asyncio
import secrets
import subprocess
import sys

import pytest

from server.core import deployment_config as dc
from server.core.ch import CHClient
from server.insights.app import provider_runtime
from server.observability.problems import HealthState, collect_problems
from server.settings import Settings
from server.workers.leader import SupervisorLease

# The CLI and server share a snapshot key private to this test.
_PUBLISH = """
import sys
from server.cli import main
from server.core import deployment_config
deployment_config.ROW_NAME = sys.argv.pop(1)
sys.exit(main())
"""


@pytest.mark.usefixtures("ch_target_required")
@pytest.mark.asyncio
async def test_publishing_an_embedding_change_restores_readiness_and_the_workers_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = f"itest_embedding_{secrets.token_hex(8)}"
    monkeypatch.setattr(dc, "ROW_NAME", name)
    monkeypatch.setattr(dc, "STATE", dc.STATE.copy())
    monkeypatch.setattr(provider_runtime, "_environment_settings", None)
    monkeypatch.setenv("LOOM_DEPLOYMENT", "1")
    monkeypatch.setenv("LOOM_BACKGROUND_WORKERS", "auto")
    monkeypatch.setenv("LOOM_EMBEDDING_PROVIDER", "")
    monkeypatch.setenv("LOOM_EMBEDDING_MODEL", "fake-ngram-3072")
    monkeypatch.setenv("LOOM_EMBEDDING_DIM", "3072")
    monkeypatch.setattr(dc, "settings", Settings())
    lease = SupervisorLease(dc.settings.workers_mode())
    lease.name = name
    ch = CHClient()
    await ch.connect()
    try:
        assert await dc.publish(ch, live=[], published_by="deploy:dev")
        monkeypatch.setenv("OPENAI_API_KEY", "test-only")
        monkeypatch.setenv("LOOM_EMBEDDING_PROVIDER", "openai")
        monkeypatch.setenv("LOOM_EMBEDDING_MODEL", "text-embedding-3-large")
        monkeypatch.setattr(dc, "settings", Settings())
        await dc.check(ch)
        assert not dc.readiness_check().ok
        await asyncio.to_thread(lease.step)
        assert not lease.held and "LOOM_EMBEDDING_MODEL" in lease.reason
        problems = collect_problems(dc.settings, HealthState(config_drift=tuple(dc.drift())))
        [problem] = [p for p in problems if p.code == "config_drift"]
        assert "loom deployment publish --yes" in problem.fix
        assert "loom reembed" in problem.fix

        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", _PUBLISH, name, "deployment", "publish", "--yes"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert await dc.read_published(ch) == dc.snapshot(dc.settings)
        await dc.check(ch)
        assert dc.readiness_check().ok
        await asyncio.to_thread(lease.step)
        assert lease.held, lease.reason
    finally:
        await asyncio.to_thread(lease.release)
        await ch.execute(
            "DELETE FROM loom.deployment_config WHERE name = {name:String}", params={"name": name}
        )
        await ch.disconnect()
