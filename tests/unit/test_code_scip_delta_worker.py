"""code_scip_delta worker: watermark guards must hold before any subprocess.

The heavy path (git + scip-clang + apply) only runs when the fast tier's
git_head has outrun scip_commit AND the host has the checkout + binary.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.index.output_mask import Unmasked
from server.code.workers.scip_delta import run_pass
from tests.unit.code_fixtures import repo_config


@pytest.fixture(autouse=True)
def _lock_dir(monkeypatch, tmp_path):
    from server.settings import settings

    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))
    # The deployment-wide entry lease is ClickHouse's; tests hold a fake one.
    from tests.unit.claims_fake import held_leases

    held_leases(monkeypatch)


def _Cfg(**overrides: Any) -> Any:
    return repo_config(
        org="clickhouse", namespace="code-clickhouse", scip_producer="clang", **overrides
    )


def _repo(git_head: str, scip_commit: str) -> AsyncMock:
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return {"git_head": git_head, "scip_commit": scip_commit}.get(key, "")

    repo.get_state.side_effect = get_state
    return repo


@pytest.mark.asyncio
async def test_current_watermarks_noop():
    repo = _repo("a" * 40, "a" * 40)
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_Cfg()],
        ),
    ):
        res = await run_pass()
    assert res.repos_checked == 1
    assert res.deltas_applied == 0 and not res.errors and not res.skipped


@pytest.mark.asyncio
async def test_unseeded_watermarks_skip():
    repo = _repo("a" * 40, "")
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_Cfg()],
        ),
    ):
        res = await run_pass()
    assert res.skipped and "watermarks not seeded" in res.skipped[0]


@pytest.mark.asyncio
async def test_fetch_does_not_recurse_submodules(monkeypatch, tmp_path):
    """git's default on-demand submodule recursion fetches every pin that
    changed anywhere in the fetched range — one pin the upstream submodule has
    since rewritten away fatals the whole fetch (contrib/sql-console stalled
    the compiler tier for 5 days this way). Only `submodule update` needs
    pins, and only the ones at git_head."""
    from server.code.app.index import compiler_tier
    from server.settings import settings

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    bare = tmp_path / "bare.git"
    bare.mkdir()
    clang = tmp_path / "scip-clang"
    clang.touch()
    monkeypatch.setattr(settings, "code_scip_checkout_dir", str(checkout))
    monkeypatch.setattr(settings, "code_git_dir", str(bare))
    monkeypatch.setattr(settings, "code_scip_clang_path", str(clang))
    monkeypatch.setattr(settings, "code_git_fetch_timeout_s", 7777.0)

    git_calls: list[tuple[str, ...]] = []
    git_kwargs: list[dict[str, Any]] = []

    async def fake_git(cwd, *args, **kw):
        git_calls.append(args)
        git_kwargs.append(kw)

    # the checkout move is `scip_full.move_checkout`, which calls the tier helper
    monkeypatch.setattr(compiler_tier, "git", fake_git)

    from server.code.app.index.sandbox import JobResult

    harness = AsyncMock(return_value=JobResult(0, b"", b""))

    repo = _repo("a" * 40, "b" * 40)
    cfg = _Cfg(
        github_token="ghs_test",
        git_remote="https://github.com/o/private",
        git_proxy_identity="acme.widgets-indexer",
    )
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[cfg],
        ),
        patch("server.code.app.index.compiler_tier.run_job", harness),
    ):
        res = await run_pass()

    assert not res.errors
    fetches = [c for c in git_calls if c[0] == "fetch"]
    assert fetches, "the delta path never fetched"
    assert "--recurse-submodules=no" in fetches[0]
    assert "token" not in git_kwargs[git_calls.index(fetches[0])]
    # the fetch of a large checkout gets the configured budget, not the helper default
    assert git_kwargs[git_calls.index(fetches[0])]["timeout_s"] == 7777.0
    # each submodule's URL is synced from the target's .gitmodules, locally, before the
    # update fetches its pins: one moved to another remote is fetched from the new one
    subs = [(c, git_kwargs[i]) for i, c in enumerate(git_calls) if c[0] == "submodule"]
    assert [c[1:3] for c, _ in subs] == [
        ("sync", "--quiet"),
        ("update", "--init"),
        ("sync", "--recursive"),
        ("update", "--init"),
    ]
    assert not any(kw.get("network") or kw.get("token") for c, kw in subs if c[1] == "sync")
    # the submodule pins come with the entry's token, so a private submodule is fetched
    sub = subs[-1][1]
    assert sub["token"] == "ghs_test" and sub["remote"] == "https://github.com/o/private"
    assert sub["proxy_identity"] == "acme.widgets-indexer"
    # the forced checkout and the submodule update get the fetch budget too
    checkout_i = next(i for i, c in enumerate(git_calls) if c[0] == "checkout")
    assert git_kwargs[checkout_i]["timeout_s"] == 7777.0
    assert sub["timeout_s"] == 7777.0


@pytest.mark.asyncio
async def test_a_hold_records_the_translation_unit_cap_its_harness_ran_under(monkeypatch, tmp_path):
    """A delta refused from a harness run at `MAX_TUS` 200, while the setting changes to
    100 during the run: the hold records 200, so the next pass, at 100, runs again."""
    import json

    from server.code.workers import scip_delta as w
    from server.settings import settings

    for d in ("checkout", "bare.git"):
        (tmp_path / d).mkdir()
    (tmp_path / "scip-clang").touch()
    monkeypatch.setattr(settings, "code_scip_checkout_dir", str(tmp_path / "checkout"))
    monkeypatch.setattr(settings, "code_git_dir", str(tmp_path / "bare.git"))
    monkeypatch.setattr(settings, "code_scip_clang_path", str(tmp_path / "scip-clang"))
    monkeypatch.setattr(settings, "code_scip_delta_max_nodes", 10)
    monkeypatch.setattr(settings, "code_scip_delta_max_tus", 200)
    from server.code.app.index import compiler_tier

    monkeypatch.setattr(compiler_tier, "git", AsyncMock())
    runs: list[str] = []
    files = [{"path": f"src/f{i}.cpp", "symbols": [], "edges": []} for i in range(5)]

    def write(path: Path, commit: str) -> None:
        path.write_text(json.dumps({"delta_version": 1, "commit": commit, "files": files}))

    async def harness(script, checkout, args, env, **kw):
        runs.append(env["MAX_TUS"])
        write(Path(env["DELTA_OUT"]), args[1])
        settings.code_scip_delta_max_tus = 100  # changed while the harness runs
        return 0, "", Unmasked(b"")

    monkeypatch.setattr(w, "run_harness", harness)
    state = {"git_head": "a" * 40, "scip_commit": "b" * 40}
    repo = _repo("a" * 40, "b" * 40)

    async def get_state(org, ns, key):
        return state.get(key, "")

    async def set_state(org, ns, key, value, detail=""):
        state[key] = value

    repo.get_state.side_effect = get_state
    repo.set_state.side_effect = set_state
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=[_Cfg()]),
    ):
        refused = await run_pass()
        again = await run_pass()
    assert refused.errors and "FileRefused" in refused.errors[0]
    assert not again.skipped and runs == ["200", "100"]


@pytest.mark.asyncio
async def test_missing_checkout_skips(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "code_scip_checkout_dir", "/nonexistent/checkout")
    repo = _repo("a" * 40, "b" * 40)
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_Cfg()],
        ),
    ):
        res = await run_pass()
    assert res.skipped and "missing" in res.skipped[0]
    assert res.deltas_applied == 0


@pytest.mark.asyncio
async def test_pass_is_recorded_in_the_worker_status_registry() -> None:
    """The pass calls `record_pass`, so /v1/admin/workers.status shows its
    last_run_at/outcome and a stalled compiler tier is visible there, not
    only in a log."""
    from server.workers.status import get_registry

    get_registry().reset()
    repo = _repo("a" * 40, "")
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_Cfg()],
        ),
    ):
        await run_pass()
    snap = get_registry().snapshot()["code_scip_delta"]
    assert snap["last_run_at"] and snap["last_error"] is None
    assert snap["last_outcome"]["repos_checked"] == 1
    assert snap["last_outcome"]["deltas_applied"] == 0
    assert snap["last_outcome"]["errors"] == 0
    assert "watermarks not seeded" in snap["last_outcome"]["reason"]


@pytest.mark.asyncio
async def test_git_timeout_names_the_command_and_retries(monkeypatch, tmp_path):
    from server.code.app.index import compiler_tier as w
    from server.code.app.index.sandbox import JobResult

    calls = {"n": 0}

    async def _job(argv, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError  # first attempt hangs past its timeout
        return JobResult(0, b"", b"")

    monkeypatch.setattr(w, "run_job", _job)
    await w.git(tmp_path, "fetch", "origin", timeout_s=0.05, retries=1)
    assert calls["n"] == 2
    calls["n"] = 0
    with pytest.raises(TimeoutError, match=r"git fetch origin in .* exceeded 0s"):
        await w.git(tmp_path, "fetch", "origin", timeout_s=0.05, retries=0)
