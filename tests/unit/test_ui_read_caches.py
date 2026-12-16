"""The two slow dashboard reads answer from a
process cache within their TTL."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.insights.app.agents as agents
from server.code.app import index_status
from server.insights.api.models_agents import AgentsConnectedInput
from server.settings import settings


@pytest.mark.asyncio
async def test_agents_connected_serves_the_same_scope_from_cache_for_a_minute(monkeypatch) -> None:
    agents.reset_connected_cache()
    calls: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None):
            calls.append(sql)
            now = datetime(2026, 9, 18, 12)
            return [
                {
                    "agent": "a",
                    "last_seen": now,
                    "first_seen": now,
                    "ops": 1,
                    "namespaces_touched": 1,
                    "primary_namespace": "ns",
                    "cost_usd": 0.0,
                }
            ]

    monkeypatch.setattr(agents, "get_client", lambda: _CH())
    inp = AgentsConnectedInput(org="acme", namespace="ns", window_hours=24)
    a = await agents.handle_agents_connected(inp)
    b = await agents.handle_agents_connected(inp)
    assert a is b and len(calls) == 1
    # a different namespace is a different question
    await agents.handle_agents_connected(
        AgentsConnectedInput(org="acme", namespace="other", window_hours=24)
    )
    assert len(calls) == 2
    # the TTL is the only thing that re-asks
    monkeypatch.setattr(agents.time, "monotonic", lambda: 1e12)
    await agents.handle_agents_connected(inp)
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_repo_status_is_computed_once_per_repository_within_the_ttl(monkeypatch) -> None:
    index_status.reset_repo_status_cache()
    n = {"calls": 0}

    async def _status(cfg: Any):
        n["calls"] += 1
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    a = await index_status._repo_status_cached(cfg)
    b = await index_status._repo_status_cached(cfg)
    assert a is b and n["calls"] == 1
    await index_status._repo_status_cached(SimpleNamespace(org="acme", namespace="code-y"))
    assert n["calls"] == 2
    index_status.reset_repo_status_cache()
    await index_status._repo_status_cached(cfg)
    assert n["calls"] == 3
    index_status.reset_repo_status_cache()  # leave nothing for the next test file


@pytest.mark.asyncio
async def test_a_stale_status_is_served_at_once_and_refreshed_behind(monkeypatch) -> None:
    import asyncio

    index_status.reset_repo_status_cache()
    n = {"calls": 0}

    async def _status(cfg: Any):
        n["calls"] += 1
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=n["calls"])

    monkeypatch.setattr(index_status, "_repo_status", _status)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    first = await index_status._repo_status_cached(cfg)
    assert first.v == 1
    # age the entry past the TTL
    key = (cfg.org, cfg.namespace)
    at, st, noted = index_status._status_cache.get(key)
    index_status._status_cache.put(key, (at - settings.code_status_ttl_s - 1, st, noted))
    stale = await index_status._repo_status_cached(cfg)
    assert stale is first  # served at once, no wait
    await asyncio.sleep(0)  # let the background refresh run
    await asyncio.sleep(0)
    fresh = await index_status._repo_status_cached(cfg)
    assert fresh.v == 2 and n["calls"] == 2
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_status_a_read_left_smaller_names_it_on_every_answer_and_is_not_published(
    monkeypatch,
) -> None:
    import asyncio

    from server.observability import degradations

    index_status.reset_repo_status_cache()
    published: list[str] = []

    async def _status(cfg: Any):
        if cfg.namespace == "code-x":
            degradations.partial("code_index", "worker_ledger_unread", ConnectionError("x"))
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    async def _publish(cfg: Any, st: Any) -> None:
        published.append(cfg.namespace)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    noted = SimpleNamespace(org="acme", namespace="code-x")
    whole = SimpleNamespace(org="acme", namespace="code-y")
    for _ in range(2):  # computed, then served from the cache
        degradations.begin()
        await index_status._repo_status_cached(noted)
        assert degradations.current() == ["code_index: worker_ledger_unread (ConnectionError)"]
        degradations.begin()
        await index_status._repo_status_cached(whole)
        assert degradations.current() == []
    await asyncio.sleep(0)
    assert published == ["code-y"]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_statuses_that_share_a_failed_ledger_read_each_name_it_and_none_is_published(
    monkeypatch,
) -> None:
    """A cold listing computes every repository's status together, and they share the one
    worker-ledger read in flight: when it fails, each status names it, so none is kept
    as whole or published."""
    import asyncio

    from server.observability import degradations
    from server.workers import status_store

    index_status.reset_repo_status_cache()
    reads: list[int] = []
    published: list[str] = []

    async def _down(*a: Any, **k: Any) -> list[dict[str, Any]]:
        reads.append(1)
        await asyncio.sleep(0.01)
        raise ConnectionError("x")

    async def _status(cfg: Any):
        await index_status._worker_passes_from_ledger()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    async def _publish(cfg: Any, st: Any) -> None:
        published.append(cfg.namespace)

    monkeypatch.setattr(status_store, "pass_summaries", _down)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    degradations.begin()
    names = ("code-x", "code-y")
    await asyncio.gather(
        *(
            index_status._compute_repo_status(SimpleNamespace(org="acme", namespace=ns))
            for ns in names
        )
    )
    await asyncio.sleep(0)
    note = "code_index: worker_ledger_unread (ConnectionError)"
    assert len(reads) == 1 and published == []
    assert [index_status._status_cache.get(("acme", ns))[2] for ns in names] == [[note], [note]]
    assert degradations.current() == [note]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror", ["lacks_the_watermark", "unreadable", "tip_unread"])
async def test_a_lag_the_clone_cannot_count_is_noted_only_when_git_cannot_read_it(
    tmp_path, monkeypatch, mirror: str
) -> None:
    """A watermark the clone does not hold is an unknown lag (-1), a miss: no `degraded`,
    and the status is published. A mirror git cannot read is a failed read: noted, and
    the status is not published, whether the clone's tip was published or had to be read
    from it."""
    import asyncio
    import subprocess

    from server.observability import degradations

    repo = tmp_path / "r"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    (repo / "f").write_text("x")
    git("add", "f")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x")
    head = git("rev-parse", "HEAD")
    git_dir = repo / ".git"
    if mirror != "lacks_the_watermark":
        git_dir = tmp_path / "not-a-repo"
        git_dir.mkdir()
    absent = "0123456789abcdef0123456789abcdef01234567"
    cfg = SimpleNamespace(org="acme", namespace="code-x", git_dir=str(git_dir), git_branch="main")
    published: list[str] = []

    async def _status(c: Any) -> Any:
        _, lags = await index_status._clone_lags(c, {}, {"git_head": -1}, lambda k: absent)
        return SimpleNamespace(org=c.org, namespace=c.namespace, lags=lags)

    async def _publish(c: Any, st: Any) -> None:
        published.append(c.namespace)

    tip = "" if mirror == "tip_unread" else head  # no clone_head row: git reads the tip
    monkeypatch.setattr(index_status, "published_clone_head", lambda state, branch: tip)
    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    index_status.reset_repo_status_cache()
    index_status._lag_cache.clear()
    degradations.begin()
    st = await index_status._repo_status_cached(cfg)
    await asyncio.sleep(0)
    assert st.lags == {"git_head": -1}
    if mirror != "lacks_the_watermark":
        assert [n.split(" (")[0] for n in degradations.current()] == ["git_mirror: lag_unknown"]
        assert published == []
    else:
        assert degradations.current() == [] and published == ["code-x"]
    index_status.reset_repo_status_cache()
