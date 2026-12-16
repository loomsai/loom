"""The Go compiler-tier worker — only `go` producers,
watermark `scip_commit_go`, a first run is a full per-module index, a
window maps its changed paths to the modules they fall under and runs the
harness over those only, an unbuildable module is named, not fatal."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.index.output_mask import Unmasked
from server.code.workers import scip_go_delta as w
from tests.unit.code_fixtures import repo_config


def _Cfg(**kw: Any) -> Any:
    return repo_config(
        **{
            "org": "org",
            "namespace": "code-go",
            "scip_producer": "go",
            "exclude_generated": True,
            **kw,
        }
    )


def _Ts() -> Any:
    return _Cfg(namespace="code-ts", scip_producer="typescript")


def _repo(git_head: str, scip_commit_go: str) -> AsyncMock:
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return {"git_head": git_head, "scip_commit_go": scip_commit_go}.get(key, "")

    repo.get_state.side_effect = get_state
    return repo


def _patched(repo, cfgs):
    return (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=cfgs),
    )


def _host(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    bare = tmp_path / "repo.git"
    bare.mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "go").write_text("")
    (tools / "scip-go").write_text("")
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(checkout))
    monkeypatch.setattr(w.settings, "code_git_dir", str(bare))
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tools))
    monkeypatch.setattr(w.settings, "code_scip_go_path", "scip-go")
    return checkout, bare


def test_modules_for_window_maps_paths_to_their_nearest_module() -> None:
    mods = ["", "svc", "svc/internal/tool", "lib"]
    changed = [
        "svc/main.go",
        "svc/internal/tool/x.go",
        "lib/go.sum",
        "docs/readme.md",
        "cmd/root.go",
        "svc/README.md",
    ]
    assert w.modules_for_window(changed, mods) == [".", "lib", "svc", "svc/internal/tool"]
    assert w.modules_for_window(["docs/x.md", "svc/ui/App.vue"], mods) == []
    assert w.modules_for_window(["other/x.go"], ["svc"]) == []  # no module above it


def test_watermark_key_and_registry_field() -> None:
    from server.code.workers.scip_apply import watermark_key_for

    assert watermark_key_for("scip-go") == "scip_commit_go" == w.WATERMARK
    assert watermark_key_for("go") == "scip_commit_go"
    assert watermark_key_for("scip-python") == "scip_commit_py"
    assert watermark_key_for("scip_harness") == "scip_commit"
    assert w.PRODUCER == "go"


@pytest.mark.asyncio
async def test_only_go_producers_are_checked_and_a_current_tier_is_a_noop():
    repo = _repo("a" * 40, "a" * 40)
    p1, p2 = _patched(repo, [_Ts(), _Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.repos_checked == 1 and res.deltas_applied == 0
    assert not res.errors and not res.skipped


@pytest.mark.asyncio
async def test_missing_toolchain_skips_with_the_reason(monkeypatch, tmp_path: Path):
    checkout, bare = _host(monkeypatch, tmp_path)
    (tmp_path / "bin" / "scip-go").unlink()
    repo = _repo("a" * 40, "")
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.skipped and "scip-go not found" in res.skipped[0]


@pytest.mark.asyncio
async def test_first_run_is_full_over_every_module_and_applies_each_delta(monkeypatch, tmp_path):
    checkout, bare = _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w.settings, "code_git_fetch_timeout_s", 7777.0)
    git_calls: list[tuple[str, ...]] = []
    git_kwargs: list[dict[str, Any]] = []

    async def fake_git(cwd, *args, **kw):
        git_calls.append(args)
        git_kwargs.append(kw)

    harness_calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        harness_calls.append((base, head, modules))
        for name in ("svc.json", "lib.json"):
            (out_dir / name).write_text(
                json.dumps(
                    {
                        "delta_version": 1,
                        "commit": head,
                        "files": [
                            {
                                "path": f"{name[:-5]}/a.go",
                                "symbols": [
                                    {"qualified_name": f"x/{name[:-5]}::F", "kind": "function"}
                                ],
                                "edges": [],
                            }
                        ],
                    }
                )
            )
        return Unmasked(b"done svc\nskip experiments/broken: go mod download failed: x\ndone lib\n")

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    # a full run expects one delta per go.mod the checkout lists
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    applied: list[str] = []

    async def fake_apply(repo, org, ns, delta, **_):
        applied.append(delta.paths[0])
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=1, symbols_new=1)

    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    repo = _repo("b" * 40, "")
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.deltas_applied == 1 and res.modules_indexed == 2 and not res.errors, res.errors
    assert harness_calls == [("--full", "b" * 40, [])]  # no watermark: every module
    assert git_calls[0][:2] == ("fetch", "--recurse-submodules=no") and str(bare) in git_calls[0]
    assert git_calls[1] == ("checkout", "--force", "b" * 40)
    # the fetch and the forced checkout get the configured budget, not the helper default
    assert git_kwargs[0]["timeout_s"] == 7777.0
    assert git_kwargs[1]["timeout_s"] == 7777.0
    assert sorted(applied) == ["lib/a.go", "svc/a.go"]
    assert res.modules_skipped == ["code-go: experiments/broken: go mod download failed: x"]
    repo.set_state.assert_any_await("org", "code-go", "scip_commit_go", "b" * 40)
    # the module that would not build fails the tier's record; the pass is no error
    _org, _ns, key, value = repo.set_state.await_args.args[:4]
    assert key == "tier_health:go" and '"state": "failing"' in value


@pytest.mark.asyncio
async def test_a_window_runs_only_the_modules_it_touched(monkeypatch, tmp_path: Path):
    checkout, bare = _host(monkeypatch, tmp_path)

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_changed(co, base, head):
        return ["svc/internal/x.go", "svc/go.sum", "docs/a.md"]

    async def fake_module_dirs(co):
        return ["", "svc", "lib"]

    harness_calls: list[tuple[str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        harness_calls.append((base, modules))
        return Unmasked(b"done svc\n")

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_changed_paths", fake_changed)
    monkeypatch.setattr(w, "_module_dirs", fake_module_dirs)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    repo = _repo("b" * 40, "a" * 40)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert harness_calls == [("a" * 40, ["svc"])]
    assert res.deltas_applied == 1 and res.modules_indexed == 0 and not res.errors
    repo.set_state.assert_any_await("org", "code-go", "scip_commit_go", "b" * 40)


@pytest.mark.asyncio
async def test_no_go_change_in_window_advances_the_watermark_without_the_harness(
    monkeypatch,
    tmp_path: Path,
):
    checkout, bare = _host(monkeypatch, tmp_path)

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_changed(co, base, head):
        return ["docs/a.md", "helm/values.yaml"]

    async def fake_module_dirs(co):
        return ["", "svc"]

    async def fake_harness(*a, **k):
        raise AssertionError("harness must not run")

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_changed_paths", fake_changed)
    monkeypatch.setattr(w, "_module_dirs", fake_module_dirs)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    repo = _repo("b" * 40, "a" * 40)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.deltas_applied == 0 and not res.errors
    repo.set_state.assert_any_await("org", "code-go", "scip_commit_go", "b" * 40)


@pytest.mark.asyncio
async def test_a_changed_generated_rule_releases_a_refused_delta(monkeypatch, tmp_path: Path):
    """A delta refused over the node cap holds the entry; turning `exclude_generated`
    on, which shrinks the delta the harness writes, runs it again at the same commit."""
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    runs: list[bool] = []

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        runs.append(cfg.exclude_generated)
        n = 0 if cfg.exclude_generated else 5
        files = [{"path": f"lib/z{i}.pb.go", "symbols": [], "edges": []} for i in range(n)]
        (out_dir / "lib.json").write_text(
            json.dumps({"delta_version": 1, "commit": head, "files": files})
        )
        return Unmasked(b"done lib\n")

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    state = {"git_head": "b" * 40}
    repo = _repo("b" * 40, "")

    async def get_state(org, ns, key):
        return state.get(key, "")

    async def set_state(org, ns, key, value, detail=""):
        state[key] = value

    repo.get_state.side_effect = get_state
    repo.set_state.side_effect = set_state

    async def run(cfg: Any) -> Any:
        p1, p2 = _patched(repo, [cfg])
        with p1, p2:
            return await w.run_pass()

    refused = await run(_Cfg(exclude_generated=False))
    held = await run(_Cfg(exclude_generated=False))
    excluded = await run(_Cfg(exclude_generated=True))
    assert refused.errors and "FileRefused" in refused.errors[0]
    assert held.skipped and runs[:1] == [False]
    assert not excluded.errors and runs == [False, True]
    assert state["scip_commit_go"] == "b" * 40


def test_harness_env_carries_the_entrys_generated_rule_and_the_module_list(monkeypatch, tmp_path):
    """The selected modules go in a NUL-separated file, not a newline-joined variable: a
    module directory is a path, and one ending in a newline would be cut by the join."""
    monkeypatch.setenv("PATH", "/usr/local/go/bin:/host/go/bin:/usr/bin")
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tmp_path))
    monkeypatch.setattr(w.settings, "code_scip_go_private", "go.example.com")
    env = w._harness_env(tmp_path, ["svc", "svc/e\n"], _Cfg())
    assert "MODULES" not in env
    assert Path(env["MODULES_FILE"]).read_bytes() == b"svc\0svc/e\n\0"
    assert env["EXCLUDE_GENERATED"] == "1"
    assert env["GOPRIVATE"] == "go.example.com" and env["GOFLAGS"] == "-mod=mod"
    assert env["PATH"].startswith(str(tmp_path))
    assert "/usr/local/go/bin" in env["PATH"] and "/host/go/bin" in env["PATH"]
    assert "MODULES_FILE" not in w._harness_env(tmp_path, [], _Cfg())


def test_harness_env_carries_no_credential_into_module_downloads(monkeypatch, tmp_path):
    """`go mod download` runs the repository's module graph, so the entry's token
    never reaches it: no extraheader, nothing that names the token. Git still
    runs with the hardened settings (no system config, https and ssh only)."""
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tmp_path))
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    private = _Cfg(github_token="ghp_secret", git_remote="https://github.com/acme/private.git")
    env = w._harness_env(tmp_path, ["svc"], private)
    assert "ghp_secret" not in " ".join(f"{k}={v}" for k, v in env.items())
    assert not any(v.startswith("AUTHORIZATION") for v in env.values())
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"


def test_each_entry_gets_its_own_module_cache(monkeypatch, tmp_path):
    """go reuses what is in GOMODCACHE without re-checking its sums, so a cache
    one repository's job can write must never be another's."""
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tmp_path))
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    mine = w._harness_env(tmp_path, [], _Cfg(namespace="code-a"))
    theirs = w._harness_env(tmp_path, [], _Cfg(namespace="code-b"))
    assert mine["GOMODCACHE"] != theirs["GOMODCACHE"] and mine["GOPATH"] != theirs["GOPATH"]
    assert w._make_cache_dirs(_Cfg(namespace="code-a")) == [
        Path(mine["GOMODCACHE"]),
        Path(mine["GOPATH"]),
    ]
    assert Path(mine["GOMODCACHE"]).is_dir()
    assert Path(mine["GOMODCACHE"]).is_relative_to(tmp_path / "modcache")


def test_cache_entry_is_private_and_marked(monkeypatch, tmp_path):
    """The entry and its org directory are 0700, and the marker names the go tier, so
    the cache sweep removes the entry once no entry names it."""
    from server.code.app.index import tier_caches

    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    (tmp_path / "modcache").mkdir()
    (tmp_path / "modcache").chmod(0o755)
    w._make_cache_dirs(_Cfg())
    entry = tmp_path / "modcache" / "org" / "code-go"
    assert stat.S_IMODE(os.stat(entry).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(entry.parent).st_mode) == 0o700
    assert tier_caches.marker_tier(entry) == "go"
    assert stat.S_IMODE(os.stat(tmp_path / "modcache").st_mode) == 0o755  # the root's own


def test_unmarked_go_entry_adopted(monkeypatch, tmp_path):
    """An entry a Go pass made before entries were marked holds mod/ and no marker: it
    is marked and kept, its downloads with it."""
    from server.code.app.index import tier_caches

    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    entry = tmp_path / "modcache" / "org" / "code-go"
    (entry / "mod" / "cache").mkdir(parents=True)
    (entry / "mod" / "cache" / "x.zip").write_text("zip")
    w._make_cache_dirs(_Cfg())
    assert tier_caches.marker_tier(entry) == "go"
    assert (entry / "mod" / "cache" / "x.zip").read_text() == "zip"


def test_jvm_marked_go_entry_refused(monkeypatch, tmp_path):
    """An entry another tier marked is not the Go tier's: refused with kind permission,
    and nothing is written into it."""
    from server.code.app.index import tier_caches
    from server.code.app.index.tier_health import ToolOutputError

    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    entry = tmp_path / "modcache" / "org" / "code-go"
    entry.mkdir(parents=True)
    tier_caches.write_marker(entry, tier_caches.MARKER, "jvm", "another tier's cache")
    (entry / "m2").mkdir()
    with pytest.raises(ToolOutputError) as refused:
        w._make_cache_dirs(_Cfg())
    assert refused.value.kind == "permission"
    assert sorted(os.listdir(entry)) == [tier_caches.MARKER, "m2"]
    assert tier_caches.marker_tier(entry) == "jvm"


def test_planted_link_at_a_cache_dir_replaced(monkeypatch, tmp_path):
    """A link left at mod/ (an earlier build without the sandbox could plant one) is
    unlinked, never followed: GOMODCACHE is a real directory of the entry's own."""
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    entry = tmp_path / "modcache" / "org" / "code-go"
    entry.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (entry / "mod").symlink_to(outside)
    modcache, gopath = w._make_cache_dirs(_Cfg())
    for d in (modcache, gopath):
        assert stat.S_ISDIR(os.lstat(d).st_mode) and stat.S_IMODE(os.lstat(d).st_mode) == 0o700
    assert os.listdir(modcache) == []
    assert os.listdir(outside) == ["keep.txt"]


@pytest.mark.asyncio
async def test_unsafe_cache_root_skips(monkeypatch, tmp_path: Path):
    """A module cache root tier_caches.unsafe_root refuses (here HOME) skips the entry
    with the reason, and nothing is written under it."""
    _host(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # Path.home() reads HOME
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(home))
    p1, p2 = _patched(_repo("a" * 40, ""), [_Cfg()])
    with p1, p2, patch.object(w, "_run_harness", new=AsyncMock()) as harness:
        res = await w.run_pass()
    [skip] = res.skipped
    assert skip.startswith(f"code-go: code_scip_go_modcache {home}: ")
    assert "HOME" in skip
    harness.assert_not_awaited()
    assert list(home.iterdir()) == []


def test_registry_gives_the_go_worker_its_own_deadline(monkeypatch):
    """The Go compiler-tier pass runs under
    `code_scip_go_delta_timeout_seconds` plus headroom for the steps around the
    harness, not the 900 s the interval implies — a first pass over a few hundred
    modules can take longer and would be cancelled with nothing applied."""
    from server.settings import settings
    from server.workers import registry

    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", True, raising=False)
    monkeypatch.setattr(settings, "code_scip_go_delta_timeout_seconds", 7200, raising=False)
    monkeypatch.setattr(settings, "code_scip_delta_enabled", False, raising=False)
    monkeypatch.setattr(settings, "code_scip_ts_delta_enabled", False, raising=False)
    spec = next(w for w in registry.enabled_workers() if w.name == "code_scip_go_delta")
    # the fetch and the forced checkout each run under `code_git_fetch_timeout_s`
    fetch_s = float(settings.code_git_fetch_timeout_s)
    assert spec.deadline_seconds() == 7200.0 + registry._TIER_HEADROOM_S + 2 * fetch_s
    assert spec.interval_seconds == settings.code_scip_go_delta_interval_seconds


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "TierDegraded: svc: go mod download failed: x",
        "TierDegraded: svc: go mod download failed: dial tcp 1.2.3.4:443: connect: "
        "connection refused",
        # many modules: the stored error keeps only its end
        "TierDegraded: " + "; ".join(f"m{i}: go mod download failed: 404" for i in range(40)),
        "fatal: auth",
    ],
)
async def test_a_pass_that_builds_nothing_keeps_a_module_failure_and_clears_any_other(
    error: str,
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    state = {
        "git_head": "b" * 40,
        "scip_commit_go": "b" * 40,  # current: nothing to build
        "tier_health:go": tier_health.failed(None, "go", error, t0).to_json(),
    }
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return state.get(key, "")

    async def set_state(org, ns, key, value, detail=""):
        state[key] = value

    repo.get_state.side_effect = get_state
    repo.set_state.side_effect = set_state
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        await w.run_pass()
    still = tier_health.parse("go", state["tier_health:go"]).failing
    assert still is ("go mod download failed" in error)


@pytest.mark.asyncio
async def test_a_harness_that_failed_outright_is_a_harness_failure_not_a_module(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    async def failed(*_: Any, **__: Any) -> tuple[int, str, Unmasked]:
        out = "skip a: go mod download failed: 404\ndone b\nconvert_delta: panic: boom\n"
        return 123, out, Unmasked(out.encode())

    monkeypatch.setattr(w, "_harness_env", lambda *_: {})
    monkeypatch.setattr(w, "_make_cache_dirs", lambda *_: [])
    monkeypatch.setattr(w, "_bin_dirs", lambda: [])
    monkeypatch.setattr(w, "run_harness", failed)
    with pytest.raises(RuntimeError) as err:
        await w._run_harness(tmp_path, "a" * 40, "b" * 40, tmp_path, [], _Cfg())
    text = f"RuntimeError: {err.value}"
    assert "go mod download failed" not in text
    assert tier_health.classify(text) == "harness"


_PRIVATE = (
    "skip svc: go mod download failed: If this is a private repository, see "
    "https://go.dev/doc/faq#git_https for additional information."
)


def _stateful_repo(state: dict[str, str]) -> AsyncMock:
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return state.get(key, "")

    async def set_state(org, ns, key, value, detail=""):
        state[key] = value
        writes.append(key)

    writes: list[str] = []
    repo.get_state.side_effect = get_state
    repo.set_state.side_effect = set_state
    repo.writes = writes
    return repo


async def _one_pass(monkeypatch, tmp_path: Path, state: dict[str, str], log: str) -> Any:
    _host(monkeypatch, Path(tempfile.mkdtemp(dir=tmp_path)))  # each pass its own host dirs

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        return Unmasked(log.encode())

    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    repo = _stateful_repo(state)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    return res, repo


@pytest.mark.asyncio
async def test_a_module_whose_dependency_cannot_be_fetched_is_recorded_once_not_failing(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": ""}
    res, repo = await _one_pass(monkeypatch, tmp_path, state, f"{_PRIVATE}\n")
    record = tier_health.parse("go", state["tier_health:go"])
    assert record is not None and record.state == "unavailable" and not record.failing
    assert record.kind == "dependency_unavailable" and "LOOM_CODE_SCIP_GO_PRIVATE" in record.fix
    assert not res.errors
    # the same again: nothing more is written (shown once), and it never counts passes
    state["scip_commit_go"] = ""
    _, repo = await _one_pass(monkeypatch, tmp_path, state, f"{_PRIVATE}\n")
    assert "tier_health:go" not in repo.writes
    assert tier_health.parse("go", state["tier_health:go"]).failed_passes == 0


@pytest.mark.asyncio
async def test_an_unavailable_dependency_is_kept_by_a_pass_that_builds_nothing_and_cleared_by_one_that_builds(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    note = tier_health.unavailable(None, "go", _PRIVATE, t0).to_json()
    state = {"git_head": "b" * 40, "scip_commit_go": "b" * 40, "tier_health:go": note}
    repo = _stateful_repo(state)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        await w.run_pass()  # current: nothing to build
    assert state["tier_health:go"] == note
    state["scip_commit_go"] = ""
    await _one_pass(monkeypatch, tmp_path, state, "done svc\n")
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_a_module_that_fails_for_another_reason_still_fails_the_tier(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": ""}
    log = f"{_PRIVATE}\nskip lib: go mod download failed: no matching versions\n"
    await _one_pass(monkeypatch, tmp_path, state, log)
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.failing and record.kind == "module" and "lib" in record.error
    assert "svc" in record.error  # the unreachable one is named too


@pytest.mark.asyncio
async def test_the_entry_lock_path_notes_a_dependency_it_cannot_fetch(monkeypatch) -> None:
    from server.cli import code_scip
    from server.code.domain.index import tier_health

    state: dict[str, str] = {}
    repo = _stateful_repo(state)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda ch=None: repo)
    await code_scip._record_tier("org", "code-go", "go", 0, f"{_PRIVATE}\ndone lib\n".encode())
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.state == "unavailable" and not record.failing
    # a later clean exit clears it
    await code_scip._record_tier("org", "code-go", "go", 0, b"done lib\n")
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_the_same_unreachable_modules_in_any_order_are_noted_once(
    monkeypatch, tmp_path: Path
) -> None:
    other = "skip lib: go mod download failed: If this is a private repository, see x"
    state = {"git_head": "b" * 40, "scip_commit_go": ""}
    await _one_pass(monkeypatch, tmp_path, state, f"{_PRIVATE}\n{other}\n")
    state["scip_commit_go"] = ""
    _, repo = await _one_pass(monkeypatch, tmp_path, state, f"{other}\n{_PRIVATE}\n")
    assert "tier_health:go" not in repo.writes


@pytest.mark.asyncio
async def test_a_window_with_no_go_change_keeps_the_note(monkeypatch, tmp_path: Path) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    note = tier_health.unavailable(None, "go", _PRIVATE.removeprefix("skip "), t0).to_json()
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40, "tier_health:go": note}
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["README.md"]))
    monkeypatch.setattr(w, "modules_for_window", lambda changed, dirs: [])
    await _one_pass(monkeypatch, tmp_path, state, "")
    assert state["tier_health:go"] == note and state["scip_commit_go"] == "c" * 40


def test_harness_env_passes_only_the_named_variables(monkeypatch, tmp_path):
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tmp_path))
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    monkeypatch.setenv("GOPROXY_TOKEN", "t0k")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.setattr(w.settings, "code_tier_env_passthrough", "GOPROXY_TOKEN")
    env = w._harness_env(tmp_path, [], _Cfg())
    assert env["GOPROXY_TOKEN"] == "t0k" and "OTHER_TOKEN" not in env
    assert "GOPROXY_TOKEN" not in w._harness_env(tmp_path, [], _Cfg(source="registry"))


async def _passes(
    monkeypatch, tmp_path: Path, state: dict[str, str], logs: list[str], changed: list[str]
) -> list[tuple[str, str, list[str]]]:
    """One pass per log in `logs`, over the modules `lib` and `svc`; the harness calls."""
    calls: list[tuple[str, str, list[str]]] = []
    for log in logs:
        _host(monkeypatch, Path(tempfile.mkdtemp(dir=tmp_path)))

        async def fake_harness(co, base, head, out_dir, modules, cfg, log=log):
            calls.append((base, head, modules))
            return Unmasked(log.encode())

        monkeypatch.setattr(w, "git", AsyncMock())
        monkeypatch.setattr(w, "_run_harness", fake_harness)
        monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
        monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=changed))
        p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
        with p1, p2:
            res = await w.run_pass()
        assert not res.errors, res.errors
    return calls


@pytest.mark.asyncio
async def test_a_module_that_failed_runs_again_at_the_same_commit_and_clears_the_record(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": ""}
    # the module fails once (say, a cache the toolchain could not write), then builds
    logs = ["done lib\nskip svc: scip-go failed: \n", "done svc\n"]
    calls = await _passes(monkeypatch, tmp_path, state, logs[:1], [])
    assert tier_health.parse("go", state["tier_health:go"]).failing
    # no new commit: the next pass runs the failed module alone, in full
    calls = await _passes(monkeypatch, tmp_path, state, logs[1:], [])
    assert calls == [("--full", "b" * 40, ["svc"])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"
    assert state["scip_commit_go_retry"] == "" and state["scip_commit_go"] == "b" * 40


@pytest.mark.asyncio
async def test_a_module_that_failed_in_a_window_runs_again_from_that_windows_base(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    calls = await _passes(
        monkeypatch, tmp_path, state, ["skip svc: scip-go failed: x\n"], ["svc/a.go"]
    )
    assert calls == [("a" * 40, "b" * 40, ["svc"])]
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": "a" * 40}
    # the branch moves, touching only `lib`: `svc` still runs from `a`, `lib` from `b`
    state["git_head"] = "c" * 40
    calls = await _passes(monkeypatch, tmp_path, state, ["done\n"], ["lib/a.go"])
    assert calls == [("a" * 40, "c" * 40, ["svc"]), ("b" * 40, "c" * 40, ["lib"])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"
    assert state["scip_commit_go_retry"] == "" and state["scip_commit_go"] == "c" * 40


@pytest.mark.asyncio
async def test_a_module_failure_recorded_without_its_modules_runs_every_module_again(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {"git_head": "b" * 40, "scip_commit_go": "b" * 40, "tier_health:go": record.to_json()}
    calls = await _passes(monkeypatch, tmp_path, state, ["done lib\ndone svc\n"], [])
    assert calls == [("--full", "b" * 40, [])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_a_module_failure_recorded_without_its_modules_runs_every_module_on_a_moved_branch(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40, "tier_health:go": record.to_json()}
    calls = await _passes(monkeypatch, tmp_path, state, ["done lib\ndone svc\n"], ["lib/a.go"])
    assert calls == [("--full", "c" * 40, [])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_a_full_run_for_an_unnamed_module_failure_that_times_out_runs_again(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {"git_head": "b" * 40, "scip_commit_go": "b" * 40, "tier_health:go": record.to_json()}
    calls: list[tuple[str, str, list[str]]] = []
    logs: list[str | BaseException] = [TimeoutError("harness timed out"), "done lib\ndone svc\n"]

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        log = logs.pop(0)
        if isinstance(log, BaseException):
            raise log
        return Unmasked(log.encode())

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()  # the full run stops before it names a module
    assert res.errors and tier_health.parse("go", state["tier_health:go"]).failing
    with p1, p2:
        res = await w.run_pass()  # the next pass owes the same full run
    assert not res.errors, res.errors
    assert calls == [("--full", "b" * 40, []), ("--full", "b" * 40, [])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"
    assert state["scip_commit_go"] == "b" * 40


@pytest.mark.asyncio
async def test_a_module_whose_dependency_cannot_be_fetched_is_not_retried_every_pass(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    calls = await _passes(monkeypatch, tmp_path, state, [f"{_PRIVATE}\n"], ["svc/a.go"])
    assert calls == [("a" * 40, "b" * 40, ["svc"])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "unavailable"
    assert not state.get("scip_commit_go_retry")
    # the branch has not moved, so the module does not run again
    assert await _passes(monkeypatch, tmp_path, state, [f"{_PRIVATE}\n"], []) == []


@pytest.mark.asyncio
async def test_an_unavailable_note_at_the_current_commit_does_not_run_every_module(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    note = tier_health.unavailable(None, "go", _PRIVATE.removeprefix("skip "), t0).to_json()
    state = {"git_head": "b" * 40, "scip_commit_go": "b" * 40, "tier_health:go": note}
    assert await _passes(monkeypatch, tmp_path, state, ["done lib\n"], []) == []
    assert state["tier_health:go"] == note


@pytest.mark.asyncio
async def test_a_module_that_cannot_be_fetched_runs_again_with_a_module_that_failed_beside_it(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    calls: list[tuple[str, str, list[str]]] = []
    logs = {"lib": "skip lib: scip-go failed: x\n", "svc": f"{_PRIVATE}\n"}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        return Unmasked("".join(logs[m] for m in modules).encode())

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go", "svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()  # `lib` will not build, `svc` cannot fetch a dependency
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.failing and "lib" in record.error and "svc" in record.error
    # no new commit, and `lib` builds now: `svc` runs again beside it and keeps its note
    logs["lib"] = "done lib\n"
    with p1, p2:
        await w.run_pass()
    assert calls[1:] == [("a" * 40, "b" * 40, ["lib", "svc"])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "unavailable"
    assert state["scip_commit_go_retry"] == "" and state["scip_commit_go"] == "b" * 40
    with p1, p2:
        await w.run_pass()  # the note alone is not retried
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_refused_retry_holds_its_own_run_not_the_window(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "tier_health:go": record.to_json(),
    }
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        n = 5 if base == "a" * 40 else 0  # the retry's delta from `a` is over the node cap
        for m in modules:
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(n)]
            (out_dir / f"{m}.json").write_text(
                json.dumps({"delta_version": 1, "commit": head, "files": files})
            )
        return Unmasked("".join(f"done {m}\n" for m in modules).encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        refused = await w.run_pass()
    assert refused.errors and "FileRefused" in refused.errors[0]
    assert calls == [("a" * 40, "c" * 40, ["svc"])]
    # the same inputs: the retry's run is held, the window's runs and moves the watermark
    with p1, p2:
        held = await w.run_pass()
    assert held.skipped and not held.errors, held.errors
    assert calls[1:] == [("b" * 40, "c" * 40, ["lib"])]
    assert state["scip_commit_go"] == "c" * 40
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": "a" * 40}
    assert tier_health.parse("go", state["tier_health:go"]).failing
    with p1, p2:
        await w.run_pass()  # nothing else to run: the retry stays held
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_two_refused_retries_are_both_held_and_the_window_runs(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc, api: scip-go failed:", t0)
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "1" * 40, "api": "2" * 40}),
        "tier_health:go": record.to_json(),
    }
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        n = 0 if base == "b" * 40 else 5  # both retries' deltas are over the node cap
        for m in modules:
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(n)]
            (out_dir / f"{m}.json").write_text(
                json.dumps({"delta_version": 1, "commit": head, "files": files})
            )
        return Unmasked("".join(f"done {m}\n" for m in modules).encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["api", "lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        first = await w.run_pass()  # the run from `1` is refused and held
    assert first.errors and "FileRefused" in first.errors[0]
    with p1, p2:
        second = await w.run_pass()  # it is skipped, the run from `2` is refused and held
    assert second.errors and "FileRefused" in second.errors[0]
    assert [c[0] for c in calls] == ["1" * 40, "2" * 40]
    with p1, p2:
        third = await w.run_pass()  # both are held: the window runs, the watermark moves
    assert third.skipped and not third.errors, third.errors
    assert calls[2:] == [("b" * 40, "c" * 40, ["lib"])]
    assert state["scip_commit_go"] == "c" * 40
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": "1" * 40, "api": "2" * 40}
    assert tier_health.parse("go", state["tier_health:go"]).failing
    with p1, p2:
        await w.run_pass()  # nothing else to run: both stay held
    assert len(calls) == 3


# The window's module `lib` builds, fails, cannot fetch a dependency, or writes a delta
# over the node cap; the retry `svc` from `a` builds, or is held (its delta was refused).
_WINDOW_LOGS = {
    "ok": "done lib\n",
    "broken": "skip lib: scip-go failed: x\n",
    "unavailable": _PRIVATE.replace("svc", "lib") + "\n",
    "refused": "done lib\n",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("window", sorted(_WINDOW_LOGS))
async def test_a_held_retry_keeps_the_tier_failing_whatever_its_window_does(
    monkeypatch, tmp_path: Path, window: str, held: bool
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "tier_health:go": record.to_json(),
    }
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        log = ""
        for m in modules:
            over = (m == "svc" and held) or (m == "lib" and window == "refused")
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(5)]
            (out_dir / f"{m}.json").write_text(
                json.dumps({"delta_version": 1, "commit": head, "files": files if over else []})
            )
            log += _WINDOW_LOGS[window] if m == "lib" else "done svc\n"
        return Unmasked(log.encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    if held:
        with p1, p2:
            await w.run_pass()  # the retry's delta is refused: its run is held from now on
        assert calls == [("a" * 40, "c" * 40, ["svc"])]
    with p1, p2:
        await w.run_pass()
    record = tier_health.parse("go", state["tier_health:go"])
    alone = {"ok": "ok", "broken": "failing", "unavailable": "unavailable", "refused": "failing"}
    # a held module is still owed: no record of its pass reads as anything but failing
    assert record.state == ("failing" if held else alone[window])
    if held:
        assert json.loads(state["scip_commit_go_retry"])["svc"] == "a" * 40
    if held and window == "broken":
        assert "svc" in record.error and "lib" in record.error
        assert record.kind == "module"  # the broken module's line classifies the record
    # the cap is raised: the hold releases, and every module still owed runs again
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 1000)
    with p1, p2:
        await w.run_pass()
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.state == {**alone, "refused": "ok"}[window]
    owed = {"lib": "b" * 40} if window == "broken" else {}
    assert json.loads(state["scip_commit_go_retry"] or "{}") == owed
    assert state["scip_commit_go"] == "c" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("cleared", ["ok", ""])
async def test_a_held_retry_fails_a_record_another_writer_cleared(
    monkeypatch, tmp_path: Path, cleared: str
) -> None:
    from server.code.domain.index import tier_health

    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "c" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
    }
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        for m in modules:
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(5)]
            (out_dir / f"{m}.json").write_text(
                json.dumps({"delta_version": 1, "commit": head, "files": files})
            )
        return Unmasked("".join(f"done {m}\n" for m in modules).encode())

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()  # the retry's delta is refused: its run is held from now on
    # an older build's pass at this commit clears a refusal's record (or the entry was
    # not run and its record dropped); the retry key and the hold stand
    t1 = datetime(2026, 1, 2, tzinfo=UTC)
    state["tier_health:go"] = tier_health.recovered("go", t1).to_json() if cleared else ""
    with p1, p2:
        await w.run_pass()
    assert calls == [("a" * 40, "c" * 40, ["svc"])]  # held: no harness run
    record = tier_health.parse("go", state["tier_health:go"])
    assert record is not None and record.failing and "svc" in record.error
    # the refusal's own kind and its cap-raising fix, not the generic one
    assert record.kind == "file_refused" and "LOOM_CODE_SCIP_DELTA_FILE_MAX_MB" in record.fix


# The record a Go pass leaves, whatever record it finds. The window's module `lib` (from
# `b`) builds, fails, or cannot fetch a dependency; the retry `svc` (from `a`) is held for
# a refused delta or not owed; "healed" is a held pass whose retry of `lib` (from `b`)
# builds now. Each row: (lib's log, svc held, lib owed) -> (state, kind, modules named).
_LIB_LOGS = {
    "builds": "done lib\n",
    "broken": "skip lib: scip-go failed: x\n",
    "unreachable": _PRIVATE.replace("svc", "lib") + "\n",
}
_PASSES = {
    "builds": ("builds", False, False, ("ok", "", set())),
    "broken": ("broken", False, False, ("failing", "module", {"lib"})),
    "unreachable": (
        "unreachable",
        False,
        False,
        ("unavailable", "dependency_unavailable", {"lib"}),
    ),
    "held": ("builds", True, False, ("failing", "file_refused", {"svc"})),
    "held+broken": ("broken", True, False, ("failing", "module", {"lib", "svc"})),
    "held+unreachable": ("unreachable", True, False, ("failing", "file_refused", {"lib", "svc"})),
    "healed": ("builds", True, True, ("failing", "file_refused", {"svc"})),
}
_REFUSED = (
    "FileRefused: /w/scip_go_delta_x/svc.json holds 6 `{`/`[`/`,` bytes; max 5 "
    "(code_scip_delta_max_nodes)"
)


def _stored(kind: str) -> str:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    if kind == "ok":
        return tier_health.recovered("go", t0).to_json()
    if kind == "module":
        return tier_health.failed(
            None, "go", "TierDegraded: lib: scip-go failed: old", t0
        ).to_json()
    if kind == "unavailable":
        error = _PRIVATE.replace("svc", "lib").removeprefix("skip ")
        return tier_health.unavailable(None, "go", error, t0).to_json()
    if kind == "file_refused":
        return tier_health.failed(None, "go", _REFUSED, t0).to_json()
    return ""


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["none", "ok", "module", "unavailable", "file_refused"])
@pytest.mark.parametrize("this_pass", sorted(_PASSES))
async def test_a_pass_writes_the_record_its_own_modules_give_whatever_was_stored(
    monkeypatch, tmp_path: Path, stored: str, this_pass: str
) -> None:
    from server.code.app.index.compiler_tier import _refusal_hold
    from server.code.app.index.delta_file import delta_caps
    from server.code.domain.index import tier_health

    lib_log, svc_held, lib_owed, (state_after, kind, named) = _PASSES[this_pass]
    owed = {"svc": "a" * 40} if svc_held else {}
    if lib_owed:
        owed["lib"] = "b" * 40
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps(owed) if owed else "",
        "tier_health:go": _stored(stored),
    }
    if svc_held:
        hold = _refusal_hold("a" * 40, "c" * 40, delta_caps(), w._delta_shape(_Cfg()))
        state["scip_commit_go_refused"] = json.dumps([hold])
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        log = ""
        for m in modules or ["lib", "svc"]:
            line = _LIB_LOGS[lib_log] if m == "lib" else "done svc\n"
            if line.startswith("done"):
                (out_dir / f"{m}.json").write_text(
                    json.dumps({"delta_version": 1, "commit": head, "files": []})
                )
            log += line
        return Unmasked(log.encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert not res.errors, res.errors
    assert ("a" * 40, "c" * 40, ["svc"]) not in calls  # a held run never runs
    # an ok pass over no record writes none: it reads as ok
    record = tier_health.parse("go", state["tier_health:go"]) or tier_health.TierHealth("go")
    assert (record.state, record.kind) == (state_after, kind)
    # the record names exactly this pass's modules: held, broken and unreachable alike
    assert {m for m in ("lib", "svc") if m in record.error} == named
    if kind == "module":
        assert record.fix == tier_health.fix_for("module", "")
        if svc_held and stored == "file_refused":
            # the refusal's own line stays beside the module failure, for the pass after
            assert _REFUSED in record.error
    elif kind == "dependency_unavailable":
        assert "LOOM_CODE_SCIP_GO_PRIVATE" in record.fix
    elif kind == "file_refused":
        # the cap to raise: the one the refusal named, while its record names it
        assert "LOOM_CODE_SCIP_DELTA_MAX_NODES" in record.fix
        if stored == "file_refused":
            assert record.fix == tier_health.fix_for("file_refused", _REFUSED)
    else:
        assert record.fix == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["none", "ok", "module", "unavailable", "file_refused"])
@pytest.mark.parametrize("watermark", ["b", ""])
async def test_a_pass_held_whole_writes_the_holds_record_whatever_was_stored(
    monkeypatch, tmp_path: Path, stored: str, watermark: str
) -> None:
    from server.code.app.index.compiler_tier import _refusal_hold
    from server.code.app.index.delta_file import delta_caps
    from server.code.domain.index import tier_health

    base = watermark * 40
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": base,
        "scip_commit_go_retry": "",
        "tier_health:go": _stored(stored),
    }
    # a `module` record no retry key names clears the watermark: the full run is held
    held_base = "" if stored == "module" else base
    hold = _refusal_hold(held_base, "c" * 40, delta_caps(), w._delta_shape(_Cfg()))
    state["scip_commit_go_refused"] = json.dumps([hold])
    harness = AsyncMock()
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    for _ in range(2):  # the second pass finds the record it wrote and keeps it
        with p1, p2:
            res = await w.run_pass()
        assert not res.errors, res.errors
    harness.assert_not_called()
    record = tier_health.parse("go", state["tier_health:go"])
    assert record is not None
    assert (record.state, record.kind) == ("failing", "file_refused"), record
    assert "LOOM_CODE_SCIP_DELTA_MAX_NODES" in record.fix
    if stored == "file_refused":
        assert record.fix == tier_health.fix_for("file_refused", _REFUSED)
    assert state["scip_commit_go"] == held_base


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["file_refused", "module"])
async def test_the_refusals_cap_line_survives_a_module_failing_then_building_beside_a_hold(
    monkeypatch, tmp_path: Path, stored: str
) -> None:
    """A held run keeps the refusal's own line whatever kind its record reads: a module
    that fails beside the hold, fails again, builds, and the hold goes on."""
    from server.code.app.index.compiler_tier import _refusal_hold
    from server.code.app.index.delta_file import delta_caps
    from server.code.domain.index import tier_health

    stored_json = _stored("file_refused")
    if stored == "module":
        # the record a held pass with a broken module wrote: kind `module`, line kept
        stored_json = tier_health.failed(
            None,
            "go",
            f"svc: delta refused\nlib: scip-go failed: old\n{_REFUSED}",
            datetime(2026, 1, 1, tzinfo=UTC),
            kind="module",
        ).to_json()
    hold = _refusal_hold("a" * 40, "c" * 40, delta_caps(), w._delta_shape(_Cfg()))
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "scip_commit_go_refused": json.dumps([hold]),
        "tier_health:go": stored_json,
    }
    log = [_LIB_LOGS["broken"]]

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        for m in modules:
            if log[0].startswith("done") or m != "lib":
                (out_dir / f"{m}.json").write_text(
                    json.dumps({"delta_version": 1, "commit": head, "files": []})
                )
        return Unmasked((log[0] if "lib" in modules else "done svc\n").encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    # lib fails, fails again, builds, and the hold stands for one more pass
    for logs, kind in (
        ("broken", "module"),
        ("broken", "module"),
        ("builds", "file_refused"),
        ("builds", "file_refused"),
    ):
        log[0] = _LIB_LOGS[logs]
        with p1, p2:
            res = await w.run_pass()
        assert not res.errors, res.errors
        record = tier_health.parse("go", state["tier_health:go"])
        assert record is not None and record.kind == kind, (logs, record)
        assert _REFUSED in record.error, (logs, record.error)
    assert record.fix == tier_health.fix_for("file_refused", _REFUSED)


_WITHHELD = b"output withheld: a forwarded value is too short to mask reliably"


def _printed(log: str, hide: str) -> Unmasked:
    """The harness's output as a job that forwards a value gives it."""
    if hide == "withheld":  # a 1-2 byte value withholds the whole output
        return Unmasked(log.encode(), withheld=_WITHHELD)
    return Unmasked.masking(log.encode(), [hide.encode()], b"<forwarded-value>")


@pytest.mark.asyncio
@pytest.mark.parametrize("hide", ["mod", "private", "lib", "withheld"])
async def test_the_retry_map_and_the_kind_come_from_the_lines_as_printed(
    monkeypatch, tmp_path: Path, hide: str
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    logs = {"lib": "skip lib: scip-go failed: x\n", "svc": f"{_PRIVATE}\n"}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        return _printed("".join(logs[m] for m in modules), hide)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go", "svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()  # `lib` will not build, `svc` cannot fetch a dependency
    # the real dirs, and the unreachable one is owed beside the broken one
    assert json.loads(state["scip_commit_go_retry"]) == {"lib": "a" * 40, "svc": "a" * 40}
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.failing and record.kind == "module"
    # what is stored and shown is masked, or withheld whole
    shown = record.error + "".join(res.modules_skipped)
    if hide == "withheld":
        assert "scip-go" not in shown and _WITHHELD.decode() in shown
    else:
        assert hide not in shown and "<forwarded-value>" in shown


@pytest.mark.asyncio
@pytest.mark.parametrize("hide", ["mod", "private", "withheld"])
async def test_a_module_that_cannot_be_fetched_stays_a_note_when_a_value_overlaps_its_line(
    monkeypatch, tmp_path: Path, hide: str
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        return _printed(f"{_PRIVATE}\n", hide)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.state == "unavailable"  # the kind is read as printed, not from the mask
    assert not state.get("scip_commit_go_retry")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["../x", "/etc/cron.d", "other"])
async def test_the_retry_map_admits_only_the_modules_this_run_selected(
    monkeypatch, tmp_path: Path, name: str
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    calls: list[tuple[str, str, list[str]]] = []
    # the output also names a module that was not selected, as a broken one and as one
    # whose dependency cannot be fetched
    extra = f"skip {name}: scip-go failed: x\n{_PRIVATE.replace('svc', name)}\n"
    logs = {"lib": "skip lib: scip-go failed: x\n", "svc": f"{_PRIVATE}\n"}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        return Unmasked(("".join(logs[m] for m in modules) + extra).encode())

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go", "svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()
    # only the selected modules are owed, from the base they ran at
    assert json.loads(state["scip_commit_go_retry"]) == {"lib": "a" * 40, "svc": "a" * 40}
    assert name not in state["scip_commit_go_retry"]
    # the lines are still reported
    assert tier_health.parse("go", state["tier_health:go"]).failing
    with p1, p2:
        await w.run_pass()  # no new commit: the next pass builds what the map names
    assert [modules for _, _, modules in calls] == [["lib", "svc"], ["lib", "svc"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("owed", [{"../x": "a" * 40, "lib": "a" * 40}, {"../x": "a" * 40}])
async def test_a_stored_retry_map_keeps_only_the_modules_of_the_checkout(
    monkeypatch, tmp_path: Path, owed: dict[str, str]
) -> None:
    # a build that ran beside this one can have stored a name that is no module
    state = {
        "git_head": "b" * 40,
        "scip_commit_go": "a" * 40,
        "scip_commit_go_retry": json.dumps(owed),
    }
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        return Unmasked(b"done\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()
    # the harness is never asked for `../x`, and the map is rewritten without it
    assert calls == ([("a" * 40, "b" * 40, ["lib"])] if "lib" in owed else [])
    assert "../x" not in state["scip_commit_go_retry"]
    assert state["scip_commit_go"] == "b" * 40


@pytest.mark.asyncio
async def test_a_stored_retry_map_names_the_root_module_as_a_dot(
    monkeypatch, tmp_path: Path
) -> None:
    state = {
        "git_head": "b" * 40,
        "scip_commit_go": "a" * 40,
        "scip_commit_go_retry": json.dumps({".": "a" * 40}),
    }
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        return Unmasked(b"done\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=[""]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()
    assert calls == [("a" * 40, "b" * 40, ["."])]
