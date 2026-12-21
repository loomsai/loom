"""The JVM compiler-tier worker: watermark `scip_commit_jvm`, dated when the fast tier
reached `git_head`; a first run is a full index that retires the JVM documents it no
longer emits; the toolchain is checked before anything is written; the tier takes and
cleans only a checkout it may own, and the entry's directory under `code_scip_jvm_cache`
only when it is the tier's; nothing a pass wrote in `work/` stays; a tree no build root
built, or one with sources left out, is a note, not a failure, and a pass that finds
the tier current keeps it; each pass that succeeds keeps its inputs and its watermark
in the note key, and a set watermark beside no key that reads runs in full once; a
failed build records its own kind; the harness gets the list of the target's paths the
entry's prefixes and denylist keep."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.index import compiler_tier, gitrepo, tier_caches, tier_checkout
from server.code.app.index import tier_health as tier_health_app
from server.code.app.index.entry_lock import EntryLockLost
from server.code.app.index.output_mask import Unmasked
from server.code.app.index.scip_delta import ScipApplyStats
from server.code.app.index.tier_checkout import CHECKOUT_MARKER
from server.code.app.index.tier_health import ToolOutputError
from server.code.domain.index import tier_health
from server.code.workers import scip_jvm_delta as w
from server.settings import settings
from server.workers.pass_context import PassStopped
from tests.unit.code_fixtures import repo_config

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root reads and writes any mode")

BASE = "a" * 40
HEAD = "b" * 40
NEXT = "c" * 40
# naive UTC, as code_index_state's updated_at reads
T0 = datetime(2026, 1, 1, 12, 0)
T1 = datetime(2026, 1, 1, 13, 0)
NOT_BUILT = "./ (gradle: not built by this Loom version)"


class _Repo:
    """code_index_state over a dict, each row with its value and the time it was
    written; the live compiler-tier paths for a full run."""

    def __init__(self, **state: str) -> None:
        self.state = dict(state)
        self.at = dict.fromkeys(state, T0)
        self.detail: dict[str, str] = {}
        self.writes: list[tuple[str, str, datetime | None]] = []
        self.live: set[str] = set()

    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
        return {
            key: {"value": value, "detail": self.detail.get(key, ""), "updated_at": self.at[key]}
            for key, value in self.state.items()
        }

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(
        self, org: str, ns: str, key: str, value: str, detail: str = "", at: Any = None
    ) -> None:
        self.state[key] = value
        self.at[key] = at or T1
        self.detail[key] = detail
        self.writes.append((key, value, at))

    async def live_scip_paths(self, org: str, ns: str) -> set[str]:
        return set(self.live)

    def record(self) -> tier_health.TierHealth | None:
        return tier_health.parse("jvm", self.state.get("tier_health:jvm", ""))

    def keys_written(self, since: int = 0) -> list[str]:
        """The keys of the writes from the `since`th on, in order."""
        return [key for key, _, _ in self.writes[since:]]


def _inputs(rules: int, *tools: str, at: str = HEAD, left_out: bool = True) -> str:
    """The note key a pass under `rules` that found `tools` writes at watermark `at`."""
    return json.dumps({"rules": rules, "tools": sorted(tools), "at": at, "left_out": left_out})


def _kept(**state: str) -> _Repo:
    """An entry whose last pass, of this build, succeeded at the set watermark and left
    nothing out, with the key it kept: a watermark beside no key that reads runs in full
    once."""
    key = _inputs(w._root_rules(), "mvn", at=state["scip_commit_jvm"], left_out=False)
    return _Repo(**state, **{w.NOTE_INPUTS: key})


class _Host(SimpleNamespace):
    root: Path
    checkout: Path
    bare: Path
    cache: Path
    tools: w._Tools
    git: list[tuple[str, ...]]
    harness: list[tuple[str, str]]
    tree: list[str]
    kept: list[bytes]
    applied: list[Any]
    out: str
    on_harness: Any


def _cfg(**kw: Any) -> Any:
    return repo_config(**{"org": "org", "namespace": "code-jvm", "scip_producer": "jvm", **kw})


def _entry(host: _Host, cfg: Any = None) -> Path:
    cfg = cfg or _cfg()
    return host.cache / cfg.org / cfg.namespace


def _write_delta(path: Path, head: str, paths: list[str], version: int = 3) -> None:
    files = [
        {
            "path": p,
            "symbols": [{"qualified_name": f"maven/{p}#A", "kind": "class"}],
            "edges": [],
        }
        for p in paths
    ]
    path.write_text(json.dumps({"delta_version": version, "commit": head, "files": files}))


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Host:
    """The scalar checkout, mirror and cache root under tmp_path; the toolchain, git and
    the apply faked; the harness a fake that records its call, runs `on_harness` and
    returns `out`."""
    loom = tmp_path / "loom"
    bare = tmp_path / "repo.git"
    bare.mkdir()
    monkeypatch.setattr(settings, "code_scip_checkout_dir", str(loom / "checkout"))
    monkeypatch.setattr(settings, "code_repos_root", str(loom / "repos"))
    monkeypatch.setattr(settings, "code_git_dir", str(bare))
    monkeypatch.setattr(settings, "code_scip_jvm_cache", str(tmp_path / "cache"))
    monkeypatch.setattr(settings, "code_compiler_share_mirror_packs", False)
    jdk = tmp_path / "jdk"
    tools = w._Tools(tmp_path / "bin" / "scip-java", jdk, f"{jdk}/bin:/usr/bin", [jdk], ("mvn",))
    h = _Host(
        root=tmp_path,
        checkout=loom / "checkout",
        bare=bare,
        cache=tmp_path / "cache",
        tools=tools,
        git=[],
        harness=[],
        tree=["pom.xml", "src/main/java/App.java"],
        kept=[],
        applied=[],
        out="",
        on_harness=None,
    )
    monkeypatch.setattr(w, "_tools", lambda: (tools, ""))
    monkeypatch.setattr(w, "gc_tier_checkout", AsyncMock())

    async def fake_git(cwd: Path, *args: str, **_kw: Any) -> None:
        h.git.append(args)

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(compiler_tier, "git", fake_git)

    async def fake_ls_tree(git_dir: str, sha: str) -> list[str]:
        return list(h.tree)

    monkeypatch.setattr(gitrepo, "ls_tree", fake_ls_tree)

    async def fake_harness(
        checkout: Path,
        base: str,
        head: str,
        dirs: w.JvmDirs,
        tools: Any,
        *,
        cfg: Any,
        kept: Path | None = None,
    ) -> str:
        h.harness.append((base, head))
        if kept is not None:
            h.kept.append(await asyncio.to_thread(kept.read_bytes))
        if h.on_harness is not None:
            h.on_harness(checkout, base, head, dirs)
        return h.out

    monkeypatch.setattr(w, "_run_harness", fake_harness)

    async def fake_apply(repo: Any, org: str, ns: str, delta: Any, **kw: Any) -> ScipApplyStats:
        h.applied.append((delta, kw))
        return ScipApplyStats(files=len(delta.paths))

    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    return h


async def _pass(repo: _Repo, cfg: Any = None) -> w.CodeScipJvmDeltaResult:
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=[cfg or _cfg()]),
    ):
        return await w.run_pass()


# the worker's own, before the fixture fakes them
_REAL_RUN_HARNESS = w._run_harness
_REAL_TOOLS = w._tools
_REAL_LS_TREE = gitrepo.ls_tree
_REAL_GIT = compiler_tier.git


async def _exit_with(monkeypatch: pytest.MonkeyPatch, host: _Host, code: int, out: str) -> None:
    """The real _run_harness over a run_harness that exits `code` printing `out`."""

    async def harness(*_a: Any, **_kw: Any) -> tuple[int, str, Unmasked]:
        host.harness.append(("run", ""))
        return code, out, Unmasked(out.encode())

    monkeypatch.setattr(w, "run_harness", harness)
    monkeypatch.setattr(w, "_run_harness", _REAL_RUN_HARNESS)


def _delta_out(host: _Host, paths: list[str], version: int = 3) -> None:
    def write(checkout: Path, base: str, head: str, dirs: w.JvmDirs) -> None:
        _write_delta(dirs.work / "delta.json", head, paths, version)

    host.on_harness = write


# ---------------------------------------------------------------------------
# the window and the watermark
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_current_tier_runs_nothing(host: _Host) -> None:
    ok = tier_health.recovered("jvm", T0).to_json()
    repo = _kept(git_head=HEAD, scip_commit_jvm=HEAD, **{"tier_health:jvm": ok})
    res = await _pass(repo)
    assert res.repos_checked == 1 and not res.errors and not res.skipped
    assert host.harness == [] and host.git == [] and repo.writes == []


@pytest.mark.asyncio
async def test_first_run_is_full_and_retires_gone_documents(host: _Host) -> None:
    _delta_out(host, ["src/main/java/App.java"])
    repo = _Repo(git_head=HEAD)
    repo.live = {"src/main/java/App.java", "src/main/java/Gone.java", "tools/gen.py"}
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    [(delta, kw)] = host.applied
    assert kw == {"tier": "jvm"}
    assert delta.deleted_files == ["src/main/java/Gone.java"]  # never another tier's .py
    assert res.deltas_applied == 1 and repo.state["scip_commit_jvm"] == HEAD


@pytest.mark.asyncio
async def test_window_moves_watermark_with_reached_at(host: _Host) -> None:
    _delta_out(host, ["src/main/java/App.java"])
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert not res.errors and res.deltas_applied == 1
    assert host.harness == [(BASE, HEAD)]
    assert [kw for _, kw in host.applied] == [{"tier": "jvm"}]
    assert host.applied[0][0].deleted_files == []  # a window retires only what it names
    [(_, value, at)] = [row for row in repo.writes if row[0] == "scip_commit_jvm"]
    assert value == HEAD and at == T0
    w.gc_tier_checkout.assert_awaited_once()  # the tier's own checkout, once it took it


@pytest.mark.asyncio
async def test_reached_at_is_read_before_the_target(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fast-tier pass that rewrites git_head while the target is read: the watermark is
    dated by the git_head the pass read first, never a later one it did not build."""
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    real_target = w.compiler_target

    async def moved_on(r: Any, cfg: Any) -> str:
        target = await real_target(r, cfg)
        repo.at["git_head"] = T1
        return target

    monkeypatch.setattr(w, "compiler_target", moved_on)
    await _pass(repo)
    [(_, _, at)] = [row for row in repo.writes if row[0] == "scip_commit_jvm"]
    assert at == T0


@pytest.mark.asyncio
async def test_a_git_head_written_after_the_state_read_skips(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first fast-tier pass writes git_head between the state read and the target's:
    the pass has no time to date the watermark by, so it builds nothing and writes no
    watermark, which apply time would date after the build began."""
    repo = _Repo()
    real_target = w.compiler_target

    async def first_pass_lands(r: Any, cfg: Any) -> str:
        repo.state["git_head"], repo.at["git_head"] = HEAD, T1
        return await real_target(r, cfg)

    monkeypatch.setattr(w, "compiler_target", first_pass_lands)
    res = await _pass(repo)
    assert res.skipped == ["code-jvm: git_head not seeded"] and not res.errors
    assert host.harness == [] and host.git == [] and repo.writes == []


@pytest.mark.asyncio
async def test_no_delta_moves_watermark(host: _Host) -> None:
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert not res.errors and res.deltas_applied == 0 and host.applied == []
    assert repo.state["scip_commit_jvm"] == HEAD
    assert repo.record() is not None and repo.record().state == "ok"


@pytest.mark.asyncio
async def test_delta_version_3_only(host: _Host) -> None:
    """The worker reads the version its harness writes. Another version is an invalid
    file, not a refusal the same run would meet again: the pass fails, holds nothing and
    keeps the watermark, so the next pass runs the window again."""
    _delta_out(host, ["src/main/java/App.java"], version=2)
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert res.errors and "unsupported delta_version 2" in res.errors[0]
    assert repo.state["scip_commit_jvm"] == BASE and host.applied == []
    assert "scip_commit_jvm_refused" not in repo.state
    assert repo.record().state == "failing"
    _delta_out(host, ["src/main/java/App.java"], version=3)
    res = await _pass(repo)
    assert not res.errors and repo.state["scip_commit_jvm"] == HEAD


@pytest.mark.asyncio
async def test_base_unknown_clears_watermark(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    await _exit_with(monkeypatch, host, compiler_tier.BASE_UNKNOWN_EXIT, "fatal: bad object\n")
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert repo.state["scip_commit_jvm"] == ""
    assert len(res.errors) == 1 and "the next run indexes in full" in res.errors[0]
    assert not (_entry(host) / "work").exists()


@pytest.mark.asyncio
async def test_build_failure_records_failing(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = ">> jvm build failed: app: [ERROR] app/src/main/java/App.java:[3,1] cannot find symbol"
    closing = "jvm harness: a build failed — nothing written, the window retries"
    await _exit_with(monkeypatch, host, 1, f"[ERROR] BUILD FAILURE\n{fixed}\n{closing}\n")
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert res.errors and repo.state["scip_commit_jvm"] == BASE
    record = repo.record()
    assert (record.state, record.kind) == ("failing", "jvm_build")
    assert tier_health.owner(record.kind) == "tenant"
    assert "BUILD FAILURE" in record.error
    assert tier_health.error_line(record.kind, record.error) == fixed.removeprefix(
        ">> jvm build failed: "
    )


@pytest.mark.asyncio
async def test_a_harness_crash_stays_the_harness(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Output with no fixed line, a harness that stopped before any root built, keeps
    the shared kind."""
    await _exit_with(monkeypatch, host, 1, "jvm_roots: cannot read x: No such file\n")
    await _pass(repo := _kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert repo.record().kind == "harness"


@pytest.mark.asyncio
async def test_a_failed_build_repacks_the_checkout(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that keeps failing still fetches into the checkout own_checkout accepted:
    the gc runs after it, as after an applied pass."""
    await _exit_with(monkeypatch, host, 1, "[ERROR] BUILD FAILURE\n")
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert res.errors and host.harness == [("run", "")]
    w.gc_tier_checkout.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [asyncio.CancelledError, PassStopped])
async def test_a_stopped_pass_leaves_the_gc_to_the_next(
    host: _Host, stop: type[BaseException]
) -> None:
    """A pass cancelled or stopped mid-build runs no gc, which would keep a pass the
    supervisor cut running for as long as the gc takes."""

    def stopped(*_a: Any) -> None:
        raise stop

    host.on_harness = stopped
    with pytest.raises(stop):
        await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert not (_entry(host) / "work").exists()  # _after_pass still ran
    w.gc_tier_checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_pass_whose_lease_was_lost_leaves_the_gc_to_the_next(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lease lost mid-pass (the apply's check_held raises EntryLockLost) hands the entry
    to another host: the pass runs no gc of a checkout that may be that host's now, and
    writes no watermark or record."""
    _delta_out(host, ["src/main/java/App.java"])

    async def lost(*_a: Any, **_kw: Any) -> None:
        raise EntryLockLost("code_tier:jvm")

    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", lost)
    res = await _pass(repo := _kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert res.errors == ["code-jvm: EntryLockLost: code_tier:jvm"]
    assert repo.state["scip_commit_jvm"] == BASE and repo.record() is None
    w.gc_tier_checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_note_is_written_before_the_gc(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gc, which can run for minutes, comes last: a pass cut in it has already
    written the note beside the watermark, so the next pass, finding the tier current,
    keeps the note instead of recording ok."""
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    repo = _Repo(git_head=HEAD)
    at_gc: list[tuple[str, tier_health.TierHealth | None]] = []

    async def gc(cfg: Any, producer: str) -> None:
        at_gc.append((repo.state.get("scip_commit_jvm", ""), repo.record()))

    monkeypatch.setattr(w, "gc_tier_checkout", gc)
    await _pass(repo)
    [(watermark, record)] = at_gc
    assert watermark == HEAD
    assert record is not None and (record.state, record.kind) == ("unavailable", "jvm_not_built")


# ---------------------------------------------------------------------------
# the toolchain
# ---------------------------------------------------------------------------


def _exe(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


def _toolchain(root: Path, version: str = "17.0.1") -> tuple[Path, Path]:
    """A JDK at root/jdk (java, javac, release), Maven at root/maven, and the bin
    directory root/bin holding scip-java and links to java and mvn. (jdk, bin)"""
    jdk = root / "jdk"
    _exe(jdk / "bin" / "java")
    _exe(jdk / "bin" / "javac")
    if version:
        (jdk / "release").write_text(f'JAVA_VERSION="{version}"\n')
    _exe(root / "maven" / "bin" / "mvn")
    bin_dir = root / "bin"
    _exe(bin_dir / "scip-java")
    (bin_dir / "java").symlink_to(jdk / "bin" / "java")
    (bin_dir / "mvn").symlink_to(root / "maven" / "bin" / "mvn")
    return jdk, bin_dir


@pytest.fixture
def toolchain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """The real _tools over a toolchain under tmp_path, with a server PATH that holds
    nothing and a working directory elsewhere."""
    jdk, bin_dir = _toolchain(tmp_path / "tc")
    empty = tmp_path / "empty"
    empty.mkdir()
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(settings, "code_scip_jvm_bin_dir", str(bin_dir))
    monkeypatch.setattr(settings, "code_scip_java_path", "scip-java")
    return jdk, bin_dir


@pytest.mark.asyncio
async def test_skips_off_linux(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(w, "_tools", _REAL_TOOLS)
    monkeypatch.setattr(w, "sys", SimpleNamespace(platform="darwin", executable=sys.executable))
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert res.skipped == ["code-jvm: the JVM tier runs on Linux only"]
    assert host.git == [] and host.harness == []


@pytest.mark.parametrize(
    ("enabled", "platform", "here"),
    [(True, "linux", True), (False, "linux", False), (True, "darwin", False)],
)
def test_runs_here(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, platform: str, here: bool
) -> None:
    """Whether the worker runs the tier on this host, which an upload yields to: switched
    on and on Linux, where it does not skip every pass."""
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", enabled)
    monkeypatch.setattr(w, "sys", SimpleNamespace(platform=platform, executable=sys.executable))
    assert w.runs_here() is here


@pytest.mark.asyncio
async def test_missing_tools_skip(
    host: _Host, toolchain: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _jdk, bin_dir = toolchain
    monkeypatch.setattr(w, "_tools", _REAL_TOOLS)
    for name, skip in (
        ("scip-java", "scip-java missing (scip-java on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"),
        ("java", "java missing (a JDK 17 or newer on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"),
        ("mvn", "mvn missing (Maven on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"),
    ):
        moved = bin_dir.parent / f"{name}.away"
        (bin_dir / name).rename(moved)
        try:
            res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
        finally:
            moved.rename(bin_dir / name)
        assert res.skipped == [f"code-jvm: {skip}"], name
    assert host.git == [] and host.harness == []
    assert not host.cache.exists()  # nothing written before the toolchain is checked


def test_jre_without_javac_skips(toolchain: tuple[Path, Path]) -> None:
    jdk, _ = toolchain
    (jdk / "bin" / "javac").unlink()
    tools, why = w._tools()
    assert tools is None
    assert why == f"no javac beside {jdk}/bin/java: the JVM tier needs a JDK, not a JRE"


def test_scip_java_found_in_bin_dir(
    toolchain: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, bin_dir = toolchain
    tools, why = w._tools()
    assert tools is not None, why
    assert tools.scip_java == bin_dir / "scip-java"
    names = ("e", "e/work", "e/work/home", "m2", "m2u", "g", "sbt", "coursier")
    dirs = w.JvmDirs(*(tmp_path / n for n in names))
    env = w._harness_env(dirs, tools, repo_config(), None)
    assert env["SCIP_JAVA"] == str(bin_dir / "scip-java")
    (bin_dir / "scip-java").unlink()
    assert w._tools() == (
        None,
        "scip-java missing (scip-java on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)",
    )
    plain = tmp_path / "plain-scip-java"
    plain.write_text("")
    plain.chmod(0o644)
    monkeypatch.setattr(settings, "code_scip_java_path", str(plain))
    assert w._tools() == (None, f"scip-java missing at {plain}")


def test_job_path_starts_with_the_jdk(
    toolchain: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every java and javac the build finds by name is the JDK _tools checked, never one
    earlier on the server's PATH."""
    jdk, bin_dir = toolchain
    other = tmp_path / "other"
    _exe(other / "java")
    _exe(other / "javac")
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}/usr/bin{os.pathsep}relative/bin")
    tools, why = w._tools()
    assert tools is not None, why
    assert tools.java_home == jdk
    assert tools.path.split(os.pathsep) == [str(jdk / "bin"), str(bin_dir), str(other), "/usr/bin"]


@pytest.mark.parametrize(
    ("release", "version_out", "skip"),
    [
        ("11.0.2", "", "is Java 11; scip-java 0.14.2 needs Java 17 or newer"),
        ("17.0.1", "", ""),
        ("", 'openjdk version "1.8.0_402"', "is Java 8; scip-java 0.14.2 needs Java 17 or newer"),
        ("", 'openjdk version "21.0.4" 2024-07-16', ""),
    ],
)
def test_jdk_version(
    toolchain: tuple[Path, Path], release: str, version_out: str, skip: str
) -> None:
    jdk, _ = toolchain
    (jdk / "release").unlink()
    if release:
        (jdk / "release").write_text(f'IMPLEMENTOR="x"\nJAVA_VERSION="{release}"\n')
    else:
        _exe(jdk / "bin" / "java", f"#!/bin/sh\necho '{version_out}' >&2\n")
    tools, why = w._tools()
    if skip:
        assert tools is None and why == f"{jdk} {skip}"
    else:
        assert tools is not None and why == ""


def test_an_unreadable_jdk_version_skips(toolchain: tuple[Path, Path]) -> None:
    jdk, _ = toolchain
    (jdk / "release").unlink()
    _exe(jdk / "bin" / "java", "#!/bin/sh\necho 'no version here' >&2\n")
    assert w._tools() == (None, f"no Java version readable at {jdk}")


@pytest.mark.asyncio
async def test_unsafe_cache_root_skips(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # Path.home() reads HOME
    monkeypatch.setattr(settings, "code_scip_jvm_cache", str(home))
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
    [skip] = res.skipped
    assert skip.startswith(f"code-jvm: code_scip_jvm_cache {home}: ")
    assert "HOME" in skip
    assert host.git == [] and host.harness == []
    assert list(home.iterdir()) == []


# ---------------------------------------------------------------------------
# the checkout
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _clone(path: Path) -> Path:
    """A developer's clone: one commit and an untracked file."""
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "App.java").write_text("class App {}\n")
    _git(path, "add", "-A")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c1")
    (path / "notes.txt").write_text("my notes\n")
    return path


@pytest.mark.asyncio
async def test_checkout_moved_and_cleaned_before_the_job(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    def traced(name: str, fn: Any) -> Any:
        def call(*a: Any, **kw: Any) -> Any:
            calls.append(name)
            return fn(*a, **kw)

        return call

    monkeypatch.setattr(tier_checkout, "own_checkout", traced("own", tier_checkout.own_checkout))
    monkeypatch.setattr(w, "resolve_checkout", traced("resolve", w.resolve_checkout))
    monkeypatch.setattr(tier_checkout, "mark_checkout", traced("mark", tier_checkout.mark_checkout))

    async def git(cwd: Path, *args: str, **_kw: Any) -> None:
        calls.append(args[:2])

    monkeypatch.setattr(w, "git", git)
    monkeypatch.setattr(compiler_tier, "git", git)
    host.on_harness = lambda *_a: calls.append("harness")
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert not res.errors, res.errors
    assert calls == [
        "own",
        "resolve",
        "mark",
        ("fetch", "--recurse-submodules=no"),
        ("checkout", "--force"),
        ("clean", "-ffdxq"),
        "harness",
        "mark",  # _after_pass: no git call after the job
    ]


@pytest.mark.asyncio
async def test_foreign_checkout_refused_before_the_fetch(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = _clone(host.root / "loom" / "payments")
    resolved: list[Any] = []
    monkeypatch.setattr(w, "resolve_checkout", lambda *a: resolved.append(a))
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo, _cfg(scip_checkout_dir=str(clone)))
    assert len(res.errors) == 1 and "did not create" in res.errors[0]
    record = repo.record()
    assert (record.state, record.kind) == ("failing", "permission")
    assert tier_health.OWNER_BY_KIND[record.kind] == "operator"
    assert record.error.endswith(
        f"'{clone}': permission denied (a checkout the jvm tier did not create, which it "
        "force-checks-out and cleans)"
    )
    assert "scip_checkout_dir" in record.fix
    assert resolved == [] and host.git == [] and host.harness == []
    assert (clone / "notes.txt").read_text() == "my notes\n"
    assert tier_checkout.checkout_tier(clone) is None
    assert not (clone / ".git" / CHECKOUT_MARKER).exists()


def _mirror(clone: Path, bare: Path) -> None:
    """`bare` a mirror of `clone` that holds packs."""
    bare.rmdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(clone), str(bare)], check=True)
    _git(bare, "repack", "-a", "-d", "-q")
    assert list((bare / "objects" / "pack").glob("pack-*.pack"))


def _packs(clone: Path) -> dict[str, int]:
    pack_dir = clone / ".git" / "objects" / "pack"
    return {p.name: p.stat().st_ino for p in pack_dir.iterdir()}


@pytest.mark.asyncio
async def test_foreign_checkout_keeps_its_packs(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused clone is left as it was: no mirror pack linked into it, no `.keep`
    added or removed, no gc and its gc mark kept."""
    clone = _clone(host.root / "loom" / "payments")
    _git(clone, "repack", "-a", "-d", "-q")
    mark = clone / ".git" / "loom-gc-at"
    mark.write_text("")
    os.utime(mark, (0, 0))  # a gc would be due
    _mirror(clone, host.bare)
    monkeypatch.setattr(settings, "code_compiler_share_mirror_packs", True)
    before = _packs(clone)
    res = await _pass(
        _kept(git_head=HEAD, scip_commit_jvm=BASE), _cfg(scip_checkout_dir=str(clone))
    )
    assert res.errors
    assert _packs(clone) == before
    assert mark.stat().st_mtime == 0
    w.gc_tier_checkout.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["current", "no-toolchain"])
async def test_a_pass_that_does_not_take_the_checkout_never_repacks_it(
    host: _Host, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """A pass that finds the tier current, or skips the entry, has not asked own_checkout
    about the tree: a gc there could rewrite a developer's clone, so none runs."""
    clone = _clone(host.root / "loom" / "payments")
    _git(clone, "repack", "-a", "-d", "-q")
    mark = clone / ".git" / "loom-gc-at"
    mark.write_text("")
    os.utime(mark, (0, 0))  # a gc would be due
    before = _packs(clone)
    monkeypatch.setattr(w, "gc_tier_checkout", compiler_tier.gc_tier_checkout)
    if why == "no-toolchain":
        monkeypatch.setattr(w, "_tools", lambda: (None, "mvn missing"))
    watermark = HEAD if why == "current" else BASE
    repo = _kept(git_head=HEAD, scip_commit_jvm=watermark)
    res = await _pass(repo, _cfg(scip_checkout_dir=str(clone)))
    assert not res.errors and host.harness == []
    assert _packs(clone) == before and mark.stat().st_mtime == 0


@pytest.mark.asyncio
async def test_clean_failing_twice_is_permission(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def git(cwd: Path, *args: str, **_kw: Any) -> None:
        host.git.append(args)
        if args[0] == "clean":
            raise ToolOutputError("warning: failed to remove target/classes: Permission denied")

    monkeypatch.setattr(compiler_tier, "git", git)
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert res.errors and host.harness == []
    assert [a[0] for a in host.git].count("clean") == 2
    record = repo.record()
    assert (record.state, record.kind) == ("failing", "permission")
    assert tier_health.OWNER_BY_KIND[record.kind] == "operator"
    assert f"{host.checkout}/target/classes" in record.error
    assert "chattr +i" in record.fix


@pytest.mark.asyncio
async def test_checkout_marked_after_the_pass(host: _Host) -> None:
    """An operator entry's own checkout beside the derived paths: the marker is all that
    lets the next pass take it once a build wrote into it."""
    checkout = host.root / "loom" / "payments"

    def build(co: Path, base: str, head: str, dirs: w.JvmDirs) -> None:
        (co / ".git" / CHECKOUT_MARKER).unlink()
        (co / "target").mkdir(exist_ok=True)
        (co / "target" / "App.class").write_text("")

    host.on_harness = build
    repo = _Repo(git_head=HEAD)
    cfg = _cfg(scip_checkout_dir=str(checkout))
    res = await _pass(repo, cfg)
    assert not res.errors, res.errors
    marker = checkout / ".git" / CHECKOUT_MARKER
    assert stat.S_ISREG(os.lstat(marker).st_mode)
    assert tier_checkout.checkout_tier(checkout) == "jvm"
    assert not tier_checkout.fresh_checkout(checkout)
    repo.state["git_head"] = NEXT
    res = await _pass(repo, cfg)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD), (HEAD, NEXT)]


# ---------------------------------------------------------------------------
# the entry's directory
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_work_removed_after_the_pass(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    _delta_out(host, ["src/main/java/App.java"])
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    entry = _entry(host)
    assert res.deltas_applied == 1
    assert not (entry / "work").exists()
    assert tier_caches.marker_tier(entry) == "jvm"
    await _exit_with(monkeypatch, host, 1, "[ERROR] BUILD FAILURE\n")
    repo.state["git_head"] = NEXT
    res = await _pass(repo)
    assert res.errors
    assert not (entry / "work").exists()
    assert stat.S_ISREG(os.lstat(entry / tier_caches.MARKER).st_mode)
    assert tier_caches.marker_tier(entry) == "jvm"


@pytest.mark.asyncio
async def test_full_run_empties_entry(host: _Host) -> None:
    entry = tier_caches.ensure_entry(str(host.cache), _cfg(), "jvm")
    (entry / "stray.txt").write_text("x")
    (entry / "locked").mkdir()
    (entry / "locked" / "f").write_text("x")
    (entry / "locked").chmod(0o000)
    (entry / "m2").mkdir()
    (entry / "m2" / "old.jar").write_text("x")
    seen: list[list[str]] = []
    host.on_harness = lambda co, b, h, dirs: seen.append(sorted(os.listdir(dirs.entry)))
    res = await _pass(_Repo(git_head=HEAD))
    assert not res.errors, res.errors
    caches = ["coursier", "gradle", "m2", "m2-user", "sbt"]
    assert seen == [[tier_caches.MARKER, *caches, "work"]]
    assert sorted(os.listdir(entry)) == [tier_caches.MARKER, *caches]
    assert os.listdir(entry / "m2") == []  # the caches start empty again
    assert tier_caches.marker_tier(entry) == "jvm"


@pytest.mark.asyncio
async def test_unmarked_entry_refused(host: _Host) -> None:
    entry = _entry(host)
    entry.mkdir(parents=True)
    (entry / "theirs.txt").write_text("theirs")
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert res.errors and host.harness == []
    record = repo.record()
    assert (record.state, record.kind) == ("failing", "permission")
    assert (entry / "theirs.txt").read_text() == "theirs"
    assert tier_caches.marker_tier(entry) is None
    assert repo.state["scip_commit_jvm"] == BASE


@pytest.mark.asyncio
@pytest.mark.parametrize("planted", ["deleted", "directory"])
async def test_a_job_that_replaced_the_marker_leaves_it_written_again(
    host: _Host, planted: str
) -> None:
    def job(co: Path, base: str, head: str, dirs: w.JvmDirs) -> None:
        marker = dirs.entry / tier_caches.MARKER
        marker.unlink()
        if planted == "directory":
            marker.mkdir()
            (marker / "f").write_text("x")

    host.on_harness = job
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert not res.errors, res.errors
    marker = _entry(host) / tier_caches.MARKER
    assert stat.S_ISREG(os.lstat(marker).st_mode)
    assert tier_caches.marker_tier(_entry(host)) == "jvm"
    host.on_harness = None
    repo.state["git_head"] = NEXT
    res = await _pass(repo)
    assert not res.errors and host.harness == [(BASE, HEAD), (HEAD, NEXT)]


@pytest.mark.asyncio
async def test_planted_link_at_work_replaced(host: _Host) -> None:
    entry = tier_caches.ensure_entry(str(host.cache), _cfg(), "jvm")
    outside = host.root / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (entry / "work").symlink_to(outside)
    seen: list[bool] = []
    host.on_harness = lambda co, b, h, dirs: seen.append(
        stat.S_ISDIR(os.lstat(dirs.work).st_mode) and not dirs.work.is_symlink()
    )
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert not res.errors, res.errors
    assert seen == [True]
    assert os.listdir(outside) == ["keep.txt"]
    assert (outside / "keep.txt").read_text() == "keep"


@pytest.mark.asyncio
async def test_cache_survives_window_pass(host: _Host) -> None:
    """A window keeps what the last pass's build downloaded: the next build reads its
    dependencies from m2/ instead of the network."""

    def build(co: Path, base: str, head: str, dirs: w.JvmDirs) -> None:
        (dirs.m2 / "dep.jar").write_text("jar")
        (dirs.m2_user / "settings.xml").write_text("<settings/>")

    host.on_harness = build
    repo = _Repo(git_head=HEAD)
    assert not (await _pass(repo)).errors
    seen: list[bool] = []
    host.on_harness = lambda co, b, h, dirs: seen.append((dirs.m2 / "dep.jar").exists())
    repo.state["git_head"] = NEXT
    res = await _pass(repo)
    assert not res.errors and host.harness == [("--full", HEAD), (HEAD, NEXT)]
    assert seen == [True]
    entry = _entry(host)
    assert (entry / "m2" / "dep.jar").read_text() == "jar"
    assert (entry / "m2-user" / "settings.xml").read_text() == "<settings/>"
    assert not (entry / "work").exists()


@pytest.mark.asyncio
async def test_planted_link_at_m2_replaced(host: _Host) -> None:
    """A link a job left at m2/ (the entry directory is not writable to it, but an
    earlier build without the sandbox could plant one) is unlinked, never followed."""
    entry = tier_caches.ensure_entry(str(host.cache), _cfg(), "jvm")
    outside = host.root / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (entry / "m2").symlink_to(outside)
    dirs = w.prepare_jvm_dirs(_cfg(), full=False)
    assert stat.S_ISDIR(os.lstat(dirs.m2).st_mode) and not dirs.m2.is_symlink()
    assert os.listdir(dirs.m2) == []
    assert os.listdir(outside) == ["keep.txt"]


@not_root
@pytest.mark.asyncio
async def test_entry_and_org_dir_modes(host: _Host) -> None:
    entry = _entry(host)
    entry.mkdir(parents=True)
    entry.chmod(0o755)
    entry.parent.chmod(0o755)
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert not res.errors, res.errors
    assert stat.S_IMODE(os.stat(entry).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(entry.parent).st_mode) == 0o700


# ---------------------------------------------------------------------------
# the job's environment and mounts
# ---------------------------------------------------------------------------


def _dirs(tmp_path: Path) -> w.JvmDirs:
    entry = tmp_path / "cache" / "org" / "code-jvm"
    work = entry / "work"
    return w.JvmDirs(
        entry,
        work,
        work / "home",
        entry / "m2",
        entry / "m2-user",
        entry / "gradle",
        entry / "sbt",
        entry / "coursier",
    )


def test_harness_env_holds_no_secret(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", "loom-key-value")
    monkeypatch.setenv("LOOM_WRITER_TOKEN", "writer-token-value")
    monkeypatch.setenv("HOME", str(tmp_path / "server-home"))
    dirs = _dirs(tmp_path)
    env = w._harness_env(dirs, host.tools, _cfg(github_token="ghp_entrytoken"), None)
    assert not any(k.startswith("LOOM_") for k in env)
    for secret in ("loom-key-value", "writer-token-value", "ghp_entrytoken"):
        assert secret not in "\n".join(env.values())
    assert env["HOME"] == str(dirs.work / "home")
    assert env["JVM_JOB"] == "1" and env["JVM_OWN_HOME"] == "1"
    assert Path(env["DELTA_OUT"]).parent == dirs.work
    assert env["JVM_M2"] == str(dirs.m2) and env["MAVEN_USER_HOME"] == str(dirs.m2_user)
    assert env["JVM_GRADLE_HOME"] == str(dirs.gradle) == str(dirs.entry / "gradle")
    assert env["JVM_SBT_DIR"] == str(dirs.sbt) and env["JVM_COURSIER"] == str(dirs.coursier)
    assert env["JAVA_HOME"] == str(host.tools.java_home)
    assert env["PATH"] == host.tools.path and env["MAVEN"] == "mvn"


@pytest.mark.parametrize(
    ("heap", "sandbox", "job", "logged"),
    [(8192, 8192, "6144", True), (4096, 16384, "4096", False), (4096, 8192, "4096", False)],
)
def test_heap_capped(
    host: _Host,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    heap: int,
    sandbox: int,
    job: str,
    logged: bool,
) -> None:
    monkeypatch.setattr(settings, "code_scip_jvm_heap_mb", heap)
    monkeypatch.setattr(settings, "code_sandbox_memory_mb", sandbox)
    with caplog.at_level(logging.INFO, logger=w.logger.name):
        env = w._harness_env(_dirs(tmp_path), host.tools, _cfg(), None)
    assert env["JVM_HEAP_MB"] == job
    assert any("heap capped at 6144 MiB" in r.getMessage() for r in caplog.records) is logged


@pytest.mark.parametrize(("source", "passed"), [("config", True), ("registry", False)])
def test_operator_entry_gets_passthrough(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str, passed: bool
) -> None:
    monkeypatch.setattr(settings, "code_tier_env_passthrough", "REG_TOKEN")
    monkeypatch.setenv("REG_TOKEN", "registry-secret")
    env = w._harness_env(_dirs(tmp_path), host.tools, _cfg(source=source), None)
    assert (env.get("REG_TOKEN") == "registry-secret") is passed
    assert ("REG_TOKEN" in env) is passed


@pytest.mark.asyncio
async def test_caches_are_their_own_mounts(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, Any] = {}

    async def harness(path: Path, checkout: Path, args: list[str], env: Any, **kw: Any) -> Any:
        seen.update(kw, path=path, checkout=checkout, args=args)
        return 0, "done\n", Unmasked(b"done\n")

    monkeypatch.setattr(w, "run_harness", harness)
    monkeypatch.setattr(settings, "code_scip_jvm_delta_timeout_seconds", 1234)
    dirs = _dirs(tmp_path)
    out = await _REAL_RUN_HARNESS(host.checkout, BASE, HEAD, dirs, host.tools, cfg=_cfg())
    assert out == "done\n"
    assert seen["path"].name == "run_jvm_delta.sh"
    assert seen["checkout"] == host.checkout and seen["args"] == [BASE, HEAD]
    assert seen["network"] is True and seen["out_dir"] == dirs.work
    assert seen["timeout_s"] == 1234
    assert seen["readonly"] == host.tools.mounts
    # each cache a mount of its own; the entry, which holds the marker, in no list
    assert seen["writable"] == [
        dirs.entry / n for n in ("m2", "m2-user", "gradle", "sbt", "coursier")
    ]
    assert dirs.entry not in seen["readonly"] and dirs.entry not in seen["writable"]


def test_the_supervisor_paces_and_bounds_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pass runs every `code_scip_jvm_delta_interval_seconds`, and its deadline outlives
    the harness timeout by the headroom and five git budgets: the fetch, the forced
    checkout, the clean and its one retry, and the mirror's ls-tree for the kept list."""
    from server.workers import registry

    monkeypatch.setattr(settings, "code_scip_jvm_delta_interval_seconds", 600)
    monkeypatch.setattr(settings, "code_scip_jvm_delta_timeout_seconds", 7200)
    monkeypatch.setattr(settings, "code_git_fetch_timeout_s", 300)
    spec = registry.worker_spec("code_scip_jvm_delta")
    assert spec.interval_seconds == 600
    assert spec.deadline_seconds() == 7200 + registry._TIER_HEADROOM_S + 5 * 300


@pytest.mark.asyncio
async def test_self_registered_without_sandbox_skips(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import sandbox

    monkeypatch.setattr(sandbox, "_available", False)
    cfg = _cfg(source="registry", git_remote="https://github.com/a/b.git")
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE), cfg)
    assert res.skipped == [f"code-jvm: {compiler_tier.UNSANDBOXED_SKIP}"]
    assert host.git == [] and host.harness == []


# ---------------------------------------------------------------------------
# the kept list
# ---------------------------------------------------------------------------


def _seen_by_harness(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The real _run_harness over a run_harness that records each call's env, out_dir
    and the bytes of the file JVM_KEPT names, read while the pass still holds it."""
    seen: list[dict[str, Any]] = []

    async def harness(path: Path, checkout: Path, args: list[str], env: Any, **kw: Any) -> Any:
        kept = env.get("JVM_KEPT")
        listed = await asyncio.to_thread(Path(kept).read_bytes) if kept else None
        seen.append({"env": env, "out_dir": kw["out_dir"], "kept": listed})
        return 0, "done\n", Unmasked(b"done\n")

    monkeypatch.setattr(w, "run_harness", harness)
    monkeypatch.setattr(w, "_run_harness", _REAL_RUN_HARNESS)
    return seen


def _c_sorted(names: list[str]) -> bytes:
    """`names` NUL-terminated in the order `LC_ALL=C sort -z` gives, the harness's."""
    return subprocess.run(
        ["sort", "-z"],
        input=b"".join(p.encode() + b"\0" for p in names),
        capture_output=True,
        check=True,
        env={"LC_ALL": "C"},
    ).stdout


def _mirror_with_a_name_not_utf8(host: _Host) -> str:
    """host.bare a mirror of one commit holding `app/A.java` and `app/\\xff.java`; the
    commit."""
    work = host.root / "work"
    (work / "app").mkdir(parents=True)
    (work / "app" / "A.java").write_text("class A {}\n")
    Path(os.fsdecode(os.fsencode(work / "app") + b"/\xff.java")).write_text("class B {}\n")
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c1")
    _mirror(work, host.bare)
    return _git(work, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_kept_list_follows_the_entry_s_rules(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.tree = [
        "app/pom.xml",
        "app/src/main/java/A.java",
        "tools/src/main/java/T.java",
        "vendor/lib/V.java",
    ]
    monkeypatch.setattr(settings, "code_ingest_denylist_builtin", True)
    seen = _seen_by_harness(monkeypatch)
    cfg = _cfg(path_prefixes=("app/", "vendor/"))
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE), cfg)
    assert not res.errors, res.errors
    (call,) = seen
    assert call["env"]["JVM_KEPT"] == str(call["out_dir"] / "kept.txt")
    assert call["kept"] == b"app/pom.xml\0app/src/main/java/A.java\0"


@pytest.mark.asyncio
async def test_kept_list_is_in_byte_order(host: _Host) -> None:
    host.tree = ["b/B.java", "a/a.java", "é/E.java", "Z/Z.java", "a-b/C.java"]
    res = await _pass(_kept(git_head=HEAD, scip_commit_jvm=BASE))
    assert not res.errors, res.errors
    by_sort = _c_sorted(host.tree)
    assert host.kept == [by_sort]
    assert by_sort.startswith(b"Z/Z.java\0a-b/C.java\0a/a.java\0")


@pytest.mark.asyncio
async def test_kept_list_with_a_name_that_is_not_utf8(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real ls_tree over a mirror whose commit holds `app/\\xff.java`: the name reads
    with U+FFFD, which matches no path the harness lists, and nothing raises."""
    head = _mirror_with_a_name_not_utf8(host)
    monkeypatch.setattr(gitrepo, "ls_tree", _REAL_LS_TREE)
    res = await _pass(_Repo(git_head=head))
    assert not res.errors and len(host.harness) == 1, res.errors
    assert host.kept == ["app/A.java\0app/\ufffd.java\0".encode()]


@pytest.mark.asyncio
async def test_a_mirror_that_cannot_list_fails_before_the_job(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = f"git ls-tree -r -z rc=128: fatal: reference is not a tree: {HEAD}"

    async def ls_tree(git_dir: str, sha: str) -> list[str]:
        raise gitrepo.GitError(error, 128)

    monkeypatch.setattr(gitrepo, "ls_tree", ls_tree)
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert len(res.errors) == 1 and host.harness == []
    record = repo.record()
    assert (record.state, record.kind) == ("failing", "pin_missing")
    assert record.kind == tier_health.classify(error)
    assert repo.state["scip_commit_jvm"] == BASE
    assert not (_entry(host) / "work").exists()


@pytest.mark.asyncio
async def test_the_smoke_passes_no_list(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _seen_by_harness(monkeypatch)
    dirs = _dirs(host.root)
    await w._run_harness(host.checkout, "--full", HEAD, dirs, host.tools, cfg=_cfg())
    (call,) = seen
    assert "JVM_KEPT" not in call["env"] and call["kept"] is None


# ---------------------------------------------------------------------------
# the notes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nothing_built_records_a_note(host: _Host) -> None:
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    repo = _Repo(git_head=HEAD)
    res = await _pass(repo)
    assert not res.errors and res.deltas_applied == 0
    assert repo.state["scip_commit_jvm"] == HEAD
    note = repo.record()
    assert (note.state, note.kind, note.error) == ("unavailable", "jvm_not_built", NOT_BUILT)
    assert tier_health.OWNER_BY_KIND[note.kind] == "tenant"
    assert note.fix == tier_health.fix_for("jvm_not_built", NOT_BUILT)
    assert note.fix.startswith("No build root of this repository built")
    assert repo.keys_written().count("tier_health:jvm") == 1  # no ok record over it
    host.out = "done\n"
    repo.state["git_head"] = NEXT
    res = await _pass(repo)
    assert not res.errors and repo.record().state == "ok"


LEFT_OUT = "g (gradle: not built by this Loom version)"


@pytest.mark.asyncio
async def test_left_out_line_records_a_partly_built_note(host: _Host) -> None:
    host.out = f"{w.LEFT_OUT}{LEFT_OUT}\n"
    _delta_out(host, ["src/main/java/App.java"])
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    res = await _pass(repo)
    assert not res.errors and res.deltas_applied == 1
    assert repo.state["scip_commit_jvm"] == HEAD
    note = repo.record()
    assert (note.state, note.kind, note.error) == ("unavailable", "jvm_partly_built", LEFT_OUT)
    assert note.fix == tier_health.fix_for("jvm_partly_built", LEFT_OUT)
    assert repo.keys_written().count("tier_health:jvm") == 1  # no ok record over it


@pytest.mark.asyncio
async def test_current_pass_keeps_the_partly_built_note(host: _Host) -> None:
    host.out = f"{w.LEFT_OUT}{LEFT_OUT}\n"
    repo = _Repo(git_head=HEAD)
    await _pass(repo)
    note = repo.record()
    assert note.kind == "jvm_partly_built"
    writes = len(repo.writes)
    res = await _pass(repo)  # git_head still at the target: the tier is current
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == []
    assert repo.record() == note


@pytest.mark.asyncio
async def test_note_kind_follows_the_line(host: _Host) -> None:
    """A nothing-built pass, a left-out pass, a nothing-built pass: each note has its
    pass's kind and a since of its own; a pass with neither line records ok."""
    repo = _Repo(git_head=HEAD)
    seen = []
    for n, (line, kind) in enumerate(
        [
            (w.NOTHING_BUILT, "jvm_not_built"),
            (w.LEFT_OUT, "jvm_partly_built"),
            (w.NOTHING_BUILT, "jvm_not_built"),
        ]
    ):
        host.out = f"{line}{NOT_BUILT}\n"
        repo.state["git_head"] = f"{n + 1:x}" * 40
        with patch.object(
            tier_health_app, "utc_now", return_value=datetime(2026, 1, 1, 12 + n, tzinfo=UTC)
        ):
            res = await _pass(repo)
        assert not res.errors
        note = repo.record()
        assert (note.state, note.kind) == ("unavailable", kind)
        seen.append(note.failing_since)
    assert len(set(seen)) == 3
    host.out = "done\n"
    repo.state["git_head"] = NEXT
    res = await _pass(repo)
    assert not res.errors and repo.record().state == "ok"


@pytest.mark.asyncio
async def test_current_pass_keeps_the_note(host: _Host) -> None:
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    repo = _Repo(git_head=HEAD)
    await _pass(repo)
    note = repo.record()
    writes = len(repo.writes)
    res = await _pass(repo)  # git_head still at the target: the tier is current
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == []
    assert repo.record() == note and note.last_failed_at
    ok = _kept(git_head=HEAD, scip_commit_jvm=HEAD)
    ok.state["tier_health:jvm"] = tier_health.recovered("jvm", T0).to_json()
    ok.at["tier_health:jvm"] = T0
    await _pass(ok)
    assert ok.writes == []


def test_only_the_last_note_line_counts() -> None:
    out = f"{w.NOTHING_BUILT}first\nbuilding\n{w.NOTHING_BUILT}second\n"
    assert w._note(out) == ("jvm_not_built", "second")
    assert w._note(f"{w.NOTHING_BUILT}x\n{w.LEFT_OUT}y\n") == ("jvm_partly_built", "y")
    assert w._note(f"{w.LEFT_OUT}x\nbuilding\n") == ("jvm_partly_built", "x")
    assert w._note("building\n") is None


# ---------------------------------------------------------------------------
# the note's inputs: a note is rebuilt when the root rules rise or a build tool appears,
# and a watermark without a key that reads runs in full once
# ---------------------------------------------------------------------------

_KEY = w.NOTE_INPUTS
_CLEARED = "cleared for a full run"
_FAILURE = "[ERROR] BUILD FAILURE\n"


def _noted(
    key: str | None, *, watermark: str = HEAD, git_head: str = HEAD, line: str = w.NOTHING_BUILT
) -> _Repo:
    """An entry whose last pass, at `watermark`, left sources out: its note stands, with
    `key` as the inputs it was written under (None: no key, as before the key existed)."""
    kind = dict(w.NOTES)[line]
    note = tier_health.unavailable(None, "jvm", NOT_BUILT, T0, kind=kind).to_json()
    state = {"git_head": git_head, "scip_commit_jvm": watermark, "tier_health:jvm": note}
    if key is not None:
        state[_KEY] = key
    return _Repo(**state)


def _rules(monkeypatch: pytest.MonkeyPatch, rules: int) -> None:
    monkeypatch.setattr(w, "_root_rules", lambda: rules)


def _found(monkeypatch: pytest.MonkeyPatch, host: _Host, *build_tools: str) -> None:
    tools = host.tools._replace(build_tools=build_tools)
    monkeypatch.setattr(w, "_tools", lambda: (tools, ""))


def _fail(co: Path, base: str, head: str, dirs: w.JvmDirs) -> None:
    raise w.harness_failure(1, _FAILURE, Unmasked(_FAILURE.encode()))


def _seen_watermark(
    host: _Host, repo: _Repo, seen: list[tuple[str, str]], then: Any = None
) -> None:
    """The harness records scip_commit_jvm and its detail as it starts, then runs `then`."""

    def job(co: Path, base: str, head: str, dirs: w.JvmDirs) -> None:
        seen.append((repo.state.get("scip_commit_jvm", ""), repo.detail.get("scip_commit_jvm", "")))
        if then is not None:
            then(co, base, head, dirs)

    host.on_harness = job


def _cleared_rows(repo: _Repo, since: int = 0) -> list[tuple[str, str, datetime | None]]:
    return [row for row in repo.writes[since:] if row[:2] == ("scip_commit_jvm", "")]


@pytest.mark.asyncio
async def test_note_inputs_written_with_the_note(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rules(monkeypatch, 1)
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    repo = _Repo(git_head=HEAD)
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert json.loads(repo.state[_KEY]) == {
        "rules": 1,
        "tools": ["mvn"],
        "at": HEAD,
        "left_out": True,
    }
    keys = repo.keys_written()
    assert keys.index(_KEY) < keys.index("tier_health:jvm")  # never a note without its key


@pytest.mark.asyncio
async def test_same_inputs_keep_the_note(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    _rules(monkeypatch, 1)
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    repo = _Repo(git_head=HEAD)
    await _pass(repo)
    note, writes = repo.record(), len(repo.writes)
    res = await _pass(repo)  # git_head still at the target, the inputs unchanged
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == [] and repo.record() == note


@pytest.mark.asyncio
async def test_same_rules_from_another_loom_version_keep_the_note(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upgrade that leaves the root rules alone rebuilds nothing: the key holds the
    rules, not the release."""
    import server

    _rules(monkeypatch, 1)
    monkeypatch.setattr(server, "__version__", "9.8.0")
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    repo = _Repo(git_head=HEAD)
    await _pass(repo)
    assert repo.state[_KEY] == _inputs(1, "mvn")
    note, writes = repo.record(), len(repo.writes)
    monkeypatch.setattr(server, "__version__", "9.9.0")
    res = await _pass(repo)
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == [] and repo.record() == note


@pytest.mark.asyncio
async def test_higher_rules_rebuild_every_root_once(
    host: _Host, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The release raised the root rules, so a root the noted pass skipped may build: the
    pass clears the watermark and runs in full though the tier is current, and once it
    leaves nothing out the note is gone and the key says so. The next pass runs nothing."""
    _rules(monkeypatch, 2)
    repo = _noted(_inputs(1, "mvn"))
    seen: list[tuple[str, str]] = []
    _seen_watermark(
        host,
        repo,
        seen,
        lambda co, b, h, dirs: _write_delta(
            dirs.work / "delta.json", h, ["src/main/java/App.java"]
        ),
    )
    with caplog.at_level(logging.INFO, logger=w.logger.name):
        res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert seen == [("", "note inputs changed")]
    assert f"note inputs {_inputs(1, 'mvn')}: scip_commit_jvm {_CLEARED}" in caplog.text
    assert len(host.applied) == 1 and repo.state["scip_commit_jvm"] == HEAD
    assert repo.record().state == "ok"
    assert repo.state[_KEY] == _inputs(2, "mvn", left_out=False)
    writes = len(repo.writes)
    res = await _pass(repo)
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == []


@pytest.mark.asyncio
async def test_lower_stored_rules_keep_the_note(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older build that runs the entry during a roll leaves a newer build's note and
    key alone."""
    _rules(monkeypatch, 2)
    repo = _noted(_inputs(3, "mvn"))
    note = repo.record()
    res = await _pass(repo)
    assert not res.errors and host.harness == [] and repo.writes == []
    assert repo.record() == note and repo.state[_KEY] == _inputs(3, "mvn")


@pytest.mark.asyncio
async def test_a_new_build_tool_rebuilds(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    _rules(monkeypatch, 3)
    _found(monkeypatch, host, "mvn", "sbt")
    repo = _noted(_inputs(3, "mvn"))
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert json.loads(repo.state[_KEY]) == {
        "rules": 3,
        "tools": ["mvn", "sbt"],
        "at": HEAD,
        "left_out": True,
    }


@pytest.mark.asyncio
async def test_a_lost_build_tool_keeps_the_note(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that finds fewer build tools can build only less: nothing to rebuild."""
    _rules(monkeypatch, 1)
    repo = _noted(_inputs(1, "mvn", "sbt"))
    note = repo.record()
    res = await _pass(repo)
    assert not res.errors and host.harness == [] and repo.writes == []
    assert repo.record() == note


_SBT_NOT_BUILT = "./ (sbt: not built by this Loom version)"
_SBT_MISSING = "./ (sbt: sbt is not installed for the tier; LOOM_CODE_SCIP_JVM_BIN_DIR)"


@pytest.mark.asyncio
async def test_sbt_note_rebuilt_by_the_release_that_builds_sbt(host: _Host) -> None:
    """An sbt root an earlier release skipped as not built is rebuilt once by the one that
    builds sbt: the harness's own root rules are higher than the note's."""
    repo = _noted(_inputs(w._root_rules() - 1, "mvn"))
    repo.state["tier_health:jvm"] = tier_health.unavailable(
        None, "jvm", _SBT_NOT_BUILT, T0, kind="jvm_not_built"
    ).to_json()
    host.on_harness = lambda co, b, h, dirs: _write_delta(
        dirs.work / "delta.json", h, ["src/main/scala/example/User.scala"]
    )
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert repo.record().state == "ok"
    assert repo.state[_KEY] == _inputs(w._root_rules(), "mvn", left_out=False)


@pytest.mark.asyncio
async def test_sbt_installed_rebuilds_the_skipped_root(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A root skipped because sbt was not on the job's PATH stays skipped while sbt is
    missing, and is rebuilt by the first pass that finds it: sbt joins the build tools,
    and its home is mounted for the launcher's jar."""
    _jdk, bin_dir = _toolchain(host.root / "tc")
    monkeypatch.setattr(settings, "code_scip_jvm_bin_dir", str(bin_dir))
    monkeypatch.setattr(settings, "code_scip_java_path", "scip-java")
    sbt_home = bin_dir.parent / "sbt"
    empty = host.root / "empty"
    empty.mkdir()
    # the real _tools over a server PATH that holds nothing; the pass's git keeps the test's
    with monkeypatch.context() as m:
        m.setenv("PATH", str(empty))
        without, why = _REAL_TOOLS()
        assert without is not None and without.build_tools == ("mvn",), why
        _exe(sbt_home / "bin" / "sbt")
        (bin_dir / "sbt").symlink_to(sbt_home / "bin" / "sbt")
        found, why = _REAL_TOOLS()
    assert found is not None, why
    assert found.build_tools == ("mvn", "sbt") and sbt_home in found.mounts
    repo = _noted(_inputs(w._root_rules(), "mvn"))
    repo.state["tier_health:jvm"] = tier_health.unavailable(
        None, "jvm", _SBT_MISSING, T0, kind="jvm_not_built"
    ).to_json()
    note = repo.record()
    monkeypatch.setattr(w, "_tools", lambda: (without, ""))
    res = await _pass(repo)
    assert not res.errors and host.harness == [] and repo.writes == []
    assert repo.record() == note
    monkeypatch.setattr(w, "_tools", lambda: (found, ""))
    host.on_harness = lambda co, b, h, dirs: _write_delta(
        dirs.work / "delta.json", h, ["src/main/scala/example/User.scala"]
    )
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert repo.record().state == "ok"
    assert repo.state[_KEY] == _inputs(w._root_rules(), "mvn", "sbt", left_out=False)


@pytest.mark.parametrize("linked", [False, True], ids=["home-under-home", "link-under-home"])
def test_sbt_the_job_cannot_see_is_no_build_tool(
    host: _Host, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    """An sbt the server's PATH finds under HOME is not mounted into the job, since
    `tool_mounts` refuses a directory under HOME: its home there (sdkman's, coursier's),
    or a link in a PATH directory there (`~/.local/bin/sbt`) to a home outside it, which
    the job, looking sbt up by name on its PATH, never reaches. The harness inside the
    sandbox skips every sbt root for it: it is no build tool of the note's key, which
    agrees with the harness's `--missing sbt`, and the pass after sbt is installed where
    the job sees it finds a new tool and rebuilds."""
    _jdk, bin_dir = _toolchain(host.root / "tc")
    monkeypatch.setattr(settings, "code_scip_jvm_bin_dir", str(bin_dir))
    monkeypatch.setattr(settings, "code_scip_java_path", "scip-java")
    home = host.root / "home"
    if linked:
        sbt = home / ".local" / "bin" / "sbt"
        sbt.parent.mkdir(parents=True)
        sbt.symlink_to(_exe(host.root / "opt" / "sbt" / "bin" / "sbt"))
    else:
        sbt = _exe(home / ".sdkman" / "candidates" / "sbt" / "current" / "bin" / "sbt")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(sbt.parent))
    found, why = _REAL_TOOLS()
    assert found is not None, why
    assert found.build_tools == ("mvn",)
    assert not any(mount.is_relative_to(home) for mount in found.mounts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [
        None,
        "not json",
        json.dumps({"tools": ["mvn"], "at": HEAD}),
        json.dumps({"rules": 1, "tools": ["mvn"]}),
        json.dumps({"rules": 1, "tools": ["mvn"], "at": HEAD}),
    ],
    ids=["missing", "unreadable", "no-rules", "no-watermark", "no-left-out"],
)
async def test_note_without_inputs_rebuilds_once(
    host: _Host, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    """A note written before the key existed, or beside one that does not read, has no
    key: one full pass, from a watermark dated so that every JVM file reads as stale,
    after which the note stands with its key. A key that names no watermark, an earlier
    build's, or that does not say whether its pass left sources out, reads as none even
    under the same rules."""
    _rules(monkeypatch, 1)
    repo = _noted(key)
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert _cleared_rows(repo) == [("scip_commit_jvm", "", w._VOUCHES_FOR_NONE)]
    assert repo.record().kind == "jvm_not_built"
    assert repo.state[_KEY] == _inputs(1, "mvn")
    writes = len(repo.writes)
    res = await _pass(repo)
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "at"),
    [(_inputs(1, "mvn"), T0), (None, datetime(1970, 1, 1, 0, 0, 1))],
    ids=["key", "no-key"],
)
async def test_rebuild_dates_the_cleared_watermark(
    host: _Host, key: str | None, at: datetime
) -> None:
    """Beside a key that reads, the cleared watermark keeps the time of the pass that
    moved it, so a JVM file the fast tier rewrote since still reads as stale. Beside none,
    a writer that may have skipped sources dated the row, which is dated the first second
    `scip_stale_paths` takes as a JVM watermark's instead: every JVM file reads as stale."""
    repo = _noted(key)
    state = await repo.all_state("org", "code-jvm")
    await w._rebuild_every_root(repo, _cfg(), state, w._stored_inputs(state))
    assert repo.writes == [("scip_commit_jvm", "", at)]
    assert repo.detail["scip_commit_jvm"] == "note inputs changed"


@pytest.mark.asyncio
async def test_failed_rebuild_runs_in_full_again(
    host: _Host, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A rebuild whose build fails leaves the watermark empty and the key as it was: the
    next pass runs in full again without clearing anything twice."""
    _rules(monkeypatch, 2)
    key = _inputs(1, "mvn")
    repo = _noted(key)
    host.on_harness = _fail
    with caplog.at_level(logging.INFO, logger=w.logger.name):
        res = await _pass(repo)
        assert res.errors and host.harness == [("--full", HEAD)]
        assert repo.record().failing
        assert repo.state["scip_commit_jvm"] == "" and repo.state[_KEY] == key
        assert caplog.text.count(_CLEARED) == 1
        writes = len(repo.writes)
        res = await _pass(repo)
    assert res.errors and host.harness == [("--full", HEAD)] * 2
    assert "scip_commit_jvm" not in repo.keys_written(writes)
    assert caplog.text.count(_CLEARED) == 1
    assert repo.state[_KEY] == key
    host.on_harness = None
    res = await _pass(repo)
    assert not res.errors and host.harness == [("--full", HEAD)] * 3
    assert repo.state["scip_commit_jvm"] == HEAD
    assert repo.state[_KEY] == _inputs(2, "mvn", left_out=False)


@pytest.mark.asyncio
async def test_no_toolchain_keeps_the_note(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host without the toolchain cannot rebuild: a window skips with its reason and a
    current pass keeps the note; neither writes the watermark or the key."""
    _rules(monkeypatch, 2)
    missing = "mvn missing (Maven on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"
    monkeypatch.setattr(w, "_tools", lambda: (None, missing))
    window = _noted(_inputs(1, "mvn", at=BASE), watermark=BASE)
    note = window.record()
    res = await _pass(window)
    assert res.skipped == [f"code-jvm: {missing}"] and not res.errors
    assert host.harness == [] and window.writes == [] and window.record() == note
    current = _noted(_inputs(1, "mvn"))
    res = await _pass(current)
    assert res.skipped == [] and not res.errors
    assert host.harness == [] and current.writes == [] and current.record() == note


@pytest.mark.asyncio
async def test_a_pass_without_a_note_says_so_in_the_key(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that succeeds and leaves nothing out writes the key with `"left_out": false`
    at its watermark, never empty, before the ok record: a later rise in the rules has
    nothing to rebuild for, and _tools is not read. A window from such a key is a window,
    and the key moves with the watermark."""
    _rules(monkeypatch, 1)
    host.out = f"{w.NOTHING_BUILT}{NOT_BUILT}\n"
    repo = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    await _pass(repo)
    assert repo.state[_KEY] == _inputs(1, "mvn")
    host.out = "done\n"
    repo.state["git_head"] = NEXT
    writes = len(repo.writes)
    res = await _pass(repo)
    assert not res.errors, res.errors
    keys = repo.keys_written(writes)
    assert repo.state[_KEY] == _inputs(1, "mvn", at=NEXT, left_out=False)
    assert keys.index(_KEY) < keys.index("tier_health:jvm")
    assert repo.record().state == "ok"
    with monkeypatch.context() as m:
        _rules(m, 2)
        looked: list[int] = []
        m.setattr(w, "_tools", lambda: looked.append(1) or (host.tools, ""))
        writes = len(repo.writes)
        res = await _pass(repo)  # the target unchanged
    assert not res.errors and host.harness == [(BASE, HEAD), (HEAD, NEXT)]
    assert repo.writes[writes:] == [] and looked == []
    other = _kept(git_head=HEAD, scip_commit_jvm=BASE)
    assert not (await _pass(other)).errors
    assert host.harness[-1] == (BASE, HEAD) and not _cleared_rows(other)
    assert other.state[_KEY] == _inputs(1, "mvn", left_out=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("watermark", [HEAD, BASE], ids=["current", "window"])
@pytest.mark.parametrize("key", [None, ""], ids=["missing", "empty"])
async def test_a_watermark_without_a_key_runs_in_full_once(
    host: _Host,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    watermark: str,
    key: str | None,
) -> None:
    """A build that keeps no key after a pass that leaves nothing out moved the watermark
    (an older build, during a roll or after a rollback), maybe past sources it does not
    read, such as Kotlin under a Gradle root that owned no source it reads, so it wrote
    no note. Whatever the roots, with an ok record and the tier current or a window
    ahead, the pass clears the watermark, dated so that every JVM file reads as stale,
    and runs in full. That pass leaves nothing out and writes the key, so the next pass
    runs nothing."""
    _rules(monkeypatch, 2)
    ok = tier_health.recovered("jvm", T0).to_json()
    state = {"git_head": HEAD, "scip_commit_jvm": watermark, "tier_health:jvm": ok}
    if key is not None:
        state[_KEY] = key
    repo = _Repo(**state)
    kotlin = ["app/src/main/kotlin/com/acme/Item.kt"]
    seen: list[tuple[str, str]] = []
    _seen_watermark(
        host,
        repo,
        seen,
        lambda co, b, h, dirs: _write_delta(dirs.work / "delta.json", h, kotlin),
    )
    with caplog.at_level(logging.INFO, logger=w.logger.name):
        res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert seen == [("", "note inputs changed")]
    assert _cleared_rows(repo) == [("scip_commit_jvm", "", w._VOUCHES_FOR_NONE)]
    assert f"note inputs none: scip_commit_jvm {_CLEARED}" in caplog.text
    assert host.applied[-1][0].paths == kotlin
    assert repo.state["scip_commit_jvm"] == HEAD and repo.record().state == "ok"
    assert repo.state[_KEY] == _inputs(2, "mvn", left_out=False)
    writes = len(repo.writes)
    res = await _pass(repo)
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("record", ["ok", "note"])
@pytest.mark.parametrize("left_out", [False, True], ids=["nothing-left-out", "noted"])
async def test_a_key_written_at_another_watermark_runs_in_full_once(
    host: _Host, monkeypatch: pytest.MonkeyPatch, record: str, left_out: bool
) -> None:
    """This build's pass at BASE wrote its key there, whether it left sources out or not.
    An upload, or an earlier worker build that keeps no key, then moved the watermark to
    HEAD under the same root rules, maybe past Kotlin under a Gradle root it does not
    read, and left the key alone: with no note, or with a note of what it skipped. The
    key names BASE, not the set watermark, so it does not read: the pass clears the
    watermark, dated so that every JVM file reads as stale, and runs in full once, and
    the next pass runs nothing."""
    _rules(monkeypatch, 2)
    repo = _noted(_inputs(2, "mvn", at=BASE, left_out=left_out))
    if record == "ok":
        repo.state["tier_health:jvm"] = tier_health.recovered("jvm", T0).to_json()
    kotlin = ["app/src/main/kotlin/com/acme/Item.kt"]
    seen: list[tuple[str, str]] = []
    _seen_watermark(
        host,
        repo,
        seen,
        lambda co, b, h, dirs: _write_delta(dirs.work / "delta.json", h, kotlin),
    )
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert seen == [("", "note inputs changed")]
    assert _cleared_rows(repo) == [("scip_commit_jvm", "", w._VOUCHES_FOR_NONE)]
    assert host.applied[-1][0].paths == kotlin
    assert repo.state["scip_commit_jvm"] == HEAD and repo.record().state == "ok"
    assert repo.state[_KEY] == _inputs(2, "mvn", left_out=False)
    writes = len(repo.writes)
    res = await _pass(repo)
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == []


@pytest.mark.asyncio
async def test_a_note_beside_a_key_that_left_nothing_out_runs_in_full_once(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A note stands beside a key at the watermark that says nothing was left out: a
    writer that keeps no key noted a pass at that commit, or the ok record of the key's
    pass was not written. The key does not read: one full pass, which leaves nothing out
    and replaces the note with an ok record, and the next pass at the same target runs
    nothing."""
    _rules(monkeypatch, 2)
    key = _inputs(2, "mvn", left_out=False)
    repo = _noted(key)
    seen: list[tuple[str, str]] = []
    _seen_watermark(
        host,
        repo,
        seen,
        lambda co, b, h, dirs: _write_delta(
            dirs.work / "delta.json", h, ["src/main/java/App.java"]
        ),
    )
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert seen == [("", "note inputs changed")]
    assert _cleared_rows(repo) == [("scip_commit_jvm", "", w._VOUCHES_FOR_NONE)]
    assert repo.state["scip_commit_jvm"] == HEAD and repo.record().state == "ok"
    assert repo.state[_KEY] == key
    writes = len(repo.writes)
    res = await _pass(repo)
    assert not res.errors and host.harness == [("--full", HEAD)]
    assert repo.writes[writes:] == []


@pytest.mark.asyncio
async def test_a_full_pass_that_leaves_nothing_out_writes_the_key(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first pass, full, that leaves nothing out writes the key, so the next commit's
    pass is a window, not another full pass, and moves that key to its watermark."""
    _rules(monkeypatch, 2)
    _delta_out(host, ["src/main/java/App.java"])
    repo = _Repo(git_head=HEAD)
    assert not (await _pass(repo)).errors
    assert repo.state[_KEY] == _inputs(2, "mvn", left_out=False)
    repo.state["git_head"] = NEXT
    assert not (await _pass(repo)).errors
    assert host.harness == [("--full", HEAD), (HEAD, NEXT)] and not _cleared_rows(repo)
    assert repo.state["scip_commit_jvm"] == NEXT
    assert repo.state[_KEY] == _inputs(2, "mvn", at=NEXT, left_out=False)


@pytest.mark.asyncio
async def test_no_toolchain_keeps_a_watermark_without_a_key(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host without the toolchain cannot run the full pass: a current pass with no key
    clears nothing and keeps its record."""
    missing = "mvn missing (Maven on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"
    monkeypatch.setattr(w, "_tools", lambda: (None, missing))
    ok = tier_health.recovered("jvm", T0).to_json()
    repo = _Repo(git_head=HEAD, scip_commit_jvm=HEAD, **{"tier_health:jvm": ok})
    res = await _pass(repo)
    assert not res.errors and not res.skipped
    assert host.harness == [] and repo.writes == []


@pytest.mark.asyncio
async def test_a_failed_pass_keeps_the_inputs(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """A window whose build fails, one whose checkout cannot move and one skipped for its
    mirror leave the key as it was; the first two replace the note's record."""
    _rules(monkeypatch, 1)
    key = _inputs(1, "mvn", at=BASE)

    async def no_checkout(*_a: Any, **_kw: Any) -> None:
        raise gitrepo.GitError("git checkout --force failed", 128)

    def no_mirror(cfg: Any, producer: str) -> tuple[None, None, str]:
        return None, None, "the mirror is not cloned yet"

    for failure in ("build", "checkout", "mirror"):
        with monkeypatch.context() as m:
            if failure == "build":
                host.on_harness = _fail
            elif failure == "checkout":
                m.setattr(tier_checkout, "move_checkout", no_checkout)
            else:
                m.setattr(w, "resolve_checkout", no_mirror)
            repo = _noted(key, watermark=BASE)
            note = repo.record()
            res = await _pass(repo)
        host.on_harness = None
        assert _KEY not in repo.keys_written() and repo.state[_KEY] == key, failure
        if failure == "mirror":
            assert res.skipped and repo.record() == note
        else:
            assert res.errors and repo.record().failing, failure


C1, C2, C3 = "1" * 40, "2" * 40, "3" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuilt_at", [C3, C2])
async def test_a_failure_after_the_note_still_rebuilds_on_higher_rules(
    host: _Host, monkeypatch: pytest.MonkeyPatch, rebuilt_at: str
) -> None:
    """A partly built pass at C1 leaves a note and its key; a failing pass at C2 replaces
    the note's record but not the key; the rules rise, and the next pass rebuilds every
    root in full though no note stands. At C3 the build succeeds and leaves nothing out;
    at C2 it fails again while svc is broken, and the key stays for the next pass."""
    _rules(monkeypatch, 1)
    repo = _Repo(git_head=C1)
    host.out = f"{w.LEFT_OUT}{LEFT_OUT}\n"
    _delta_out(host, ["svc/src/main/java/A.java"])
    assert not (await _pass(repo)).errors
    key = _inputs(1, "mvn", at=C1)
    assert repo.record().kind == "jvm_partly_built" and repo.state[_KEY] == key
    assert repo.state["scip_commit_jvm"] == C1
    host.on_harness, host.out = _fail, ""
    repo.state["git_head"] = C2
    assert (await _pass(repo)).errors
    assert repo.record().failing and repo.state["scip_commit_jvm"] == C1
    assert repo.state[_KEY] == key
    _rules(monkeypatch, 2)
    repo.state["git_head"] = rebuilt_at
    seen: list[tuple[str, str]] = []
    rebuilt = ["svc/src/main/java/A.java", "g/src/main/java/G.java"]
    _seen_watermark(
        host,
        repo,
        seen,
        _fail
        if rebuilt_at == C2
        else lambda co, b, h, dirs: _write_delta(dirs.work / "delta.json", h, rebuilt),
    )
    res = await _pass(repo)
    assert host.harness[-1] == ("--full", rebuilt_at)
    assert seen == [("", "note inputs changed")]
    if rebuilt_at == C2:
        assert res.errors and repo.record().failing
        assert repo.state["scip_commit_jvm"] == "" and repo.state[_KEY] == key
        return
    assert not res.errors, res.errors
    assert sorted(host.applied[-1][0].paths) == sorted(rebuilt)
    assert repo.state["scip_commit_jvm"] == C3 and repo.record().state == "ok"
    assert repo.state[_KEY] == _inputs(2, "mvn", at=C3, left_out=False)


# The harness's lines for a Gradle root without its wrapper beside a Maven root that builds
_NO_WRAPPER = "g (gradle: no gradlew wrapper; Gradle is not installed for the tier)"


@pytest.mark.asyncio
async def test_a_skipped_root_beside_a_built_one_counts_on_the_pass(host: _Host) -> None:
    """Each skip line is counted on the pass and logged, never a skip of the entry; the
    left-out line gives the partly built note."""
    host.out = f"{w.ROOT_SKIPPED}{_NO_WRAPPER}\n{w.LEFT_OUT}{_NO_WRAPPER}\n"
    _delta_out(host, ["svc/src/main/java/A.java"])
    repo = _Repo(git_head=HEAD)
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert res.roots_skipped == [f"code-jvm: {_NO_WRAPPER}"] and res.skipped == []
    assert w._extras(res) == {"roots_skipped": 1}
    note = repo.record()
    assert (note.kind, note.error) == ("jvm_partly_built", _NO_WRAPPER)


@pytest.mark.asyncio
async def test_gradle_note_rebuilt_by_the_release_that_builds_gradle(host: _Host) -> None:
    """A note written before Gradle roots built, under rules 1, at the current target: this
    release's harness counts higher rules, so its first pass runs in full, and the Gradle
    root's documents apply with no note line: the note is gone and the key says so."""
    assert w._root_rules() > 1  # the harness's own, not a patched value
    repo = _noted(_inputs(1, "mvn"))
    assert repo.record().error == NOT_BUILT
    gradle = ["app/src/main/kotlin/com/acme/Item.kt", "app/src/main/java/com/acme/Legacy.java"]
    _delta_out(host, gradle)
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert sorted(host.applied[-1][0].paths) == sorted(gradle)
    assert repo.record().state == "ok"
    assert repo.state[_KEY] == _inputs(w._root_rules(), "mvn", left_out=False)
    assert repo.state["scip_commit_jvm"] == HEAD


@pytest.mark.asyncio
async def test_gradle_note_rebuilt_after_a_failure_at_the_upgrade(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under rules 1, C1 builds `svc` and notes `g`; C2 fails (`svc` broken), so a failing
    record stands at the upgrade and the watermark stays at C1. This release's first pass,
    at C3, clears the watermark and runs in full, not the window C1..C3 that would build
    `svc` alone: `g`'s unchanged files get their documents."""
    with monkeypatch.context() as earlier:
        _rules(earlier, 1)
        repo = _Repo(git_head=C1)
        host.out = f"{w.LEFT_OUT}{LEFT_OUT}\n"
        _delta_out(host, ["svc/src/main/java/A.java"])
        assert not (await _pass(repo)).errors
        assert repo.state[_KEY] == _inputs(1, "mvn", at=C1)
        host.on_harness, host.out = _fail, ""
        repo.state["git_head"] = C2
        assert (await _pass(repo)).errors
    assert repo.record().failing and repo.state["scip_commit_jvm"] == C1
    assert w._root_rules() > 1
    repo.state["git_head"] = C3
    rebuilt = ["svc/src/main/java/A.java", "g/src/main/java/G.java", "g/src/main/kotlin/K.kt"]
    _delta_out(host, rebuilt)
    res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness[-1] == ("--full", C3)
    assert sorted(host.applied[-1][0].paths) == sorted(rebuilt)
    assert repo.state["scip_commit_jvm"] == C3 and repo.record().state == "ok"
    assert repo.state[_KEY] == _inputs(w._root_rules(), "mvn", at=C3, left_out=False)


@pytest.mark.asyncio
async def test_a_skip_after_the_rebuild_clears_nothing_again(
    host: _Host, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A rebuild skipped before it runs clears the watermark once, not at every interval:
    the next passes find it empty and run in full once the mirror is there."""
    _rules(monkeypatch, 2)
    repo = _noted(_inputs(1, "mvn"))
    mirror = {"missing": True}
    real = w.resolve_checkout

    def resolve(cfg: Any, producer: str) -> Any:
        return (
            (None, None, "the mirror is not cloned yet")
            if mirror["missing"]
            else real(cfg, producer)
        )

    monkeypatch.setattr(w, "resolve_checkout", resolve)
    with caplog.at_level(logging.INFO, logger=w.logger.name):
        res = await _pass(repo)
        assert res.skipped == ["code-jvm: the mirror is not cloned yet"]
        assert _cleared_rows(repo) == [("scip_commit_jvm", "", T0)]
        assert caplog.text.count(_CLEARED) == 1
        writes = len(repo.writes)
        res = await _pass(repo)
        assert res.skipped == ["code-jvm: the mirror is not cloned yet"]
        assert "scip_commit_jvm" not in repo.keys_written(writes)
        assert caplog.text.count(_CLEARED) == 1
        mirror["missing"] = False
        writes = len(repo.writes)
        res = await _pass(repo)
    assert not res.errors, res.errors
    assert host.harness == [("--full", HEAD)]
    assert _cleared_rows(repo, writes) == [] and caplog.text.count(_CLEARED) == 1


def test_root_rules_read_from_the_harness() -> None:
    import importlib.util

    from server.core.paths import SCIP_HARNESS_DIR

    spec = importlib.util.spec_from_file_location(
        "jvm_roots_rules", SCIP_HARNESS_DIR / "jvm_roots.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert w._root_rules() == module.ROOT_RULES


def test_the_toolchain_names_its_build_tools(toolchain: tuple[Path, Path]) -> None:
    tools, why = w._tools()
    assert tools is not None, why
    assert tools.build_tools == ("mvn",)


# ---------------------------------------------------------------------------
# the keep rule end to end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_entry_never_builds_a_root_its_prefixes_exclude(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real harness in job mode, without the sandbox, over a checkout the real git
    steps move to the head and the kept list the real ls_tree gives: an entry whose
    prefixes keep `app/` builds the root `app` alone; the Maven root `tools` is never
    built, the skipped Gradle root `tools2` shows on its skip line alone, and no note
    stands for sources it does not keep."""
    from server.code.app.index import sandbox
    from tests.unit.test_run_jvm_delta_upload_mode import (
        _FAKE_MVN,
        _FAKE_PYTHON,
        _FAKE_SCIP_JAVA,
        _POM,
    )

    work = host.root / "work"
    files = {
        "app/pom.xml": _POM.replace("__ARTIFACT__", "app"),
        "app/src/main/java/App.java": "class App {}\n",
        "tools/pom.xml": _POM.replace("__ARTIFACT__", "tools"),
        "tools/src/main/java/Tools.java": "class Tools {}\n",
        "tools2/build.gradle": "plugins { id 'java' }\n",
        "tools2/src/main/java/T2.java": "class T2 {}\n",
    }
    for rel, text in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c1")
    head = _git(work, "rev-parse", "HEAD")
    _mirror(work, host.bare)

    _exe(host.tools.scip_java, _FAKE_SCIP_JAVA)
    _exe(host.tools.java_home / "bin" / "mvn", _FAKE_MVN)
    python = host.tools.scip_java.with_name("python")
    _exe(python, _FAKE_PYTHON)
    real_env = w._harness_env
    monkeypatch.setattr(w, "_harness_env", lambda *a: {**real_env(*a), "PYTHON": str(python)})
    outs: list[str] = []

    async def run(*a: Any, **kw: Any) -> str:
        outs.append(await _REAL_RUN_HARNESS(*a, **kw))
        return outs[-1]

    monkeypatch.setattr(w, "_run_harness", run)
    monkeypatch.setattr(w, "_apply", AsyncMock(return_value=None))
    monkeypatch.setattr(gitrepo, "ls_tree", _REAL_LS_TREE)
    monkeypatch.setattr(w, "git", _REAL_GIT)  # the fetch and the forced checkout
    monkeypatch.setattr(compiler_tier, "git", _REAL_GIT)
    monkeypatch.setattr(sandbox, "_available", False)
    monkeypatch.setattr(settings, "code_sandbox_required", False)

    repo = _Repo(git_head=head)
    res = await _pass(repo, _cfg(path_prefixes=("app/",)))
    assert not res.errors, res.errors
    calls = (host.root / "calls").read_text().splitlines()
    assert [c for c in calls if c.startswith("scip-java in ")] == [
        f"scip-java in {host.checkout}/app"
    ]
    (out,) = outs
    lines = out.splitlines()
    assert [line for line in lines if line.startswith(">> jvm build:")] == [
        ">> jvm build: app (maven)"
    ]
    assert [line for line in lines if "tools2" in line] == [
        ">> jvm root skipped: tools2 (gradle: no gradlew wrapper; Gradle is not installed for "
        "the tier)"
    ]
    # a skipped root is counted on the pass, never a skip of the entry
    assert res.roots_skipped == [
        "code-jvm: tools2 (gradle: no gradlew wrapper; Gradle is not installed for the tier)"
    ]
    assert res.skipped == []
    assert w._note(out) is None
    assert repo.record().state == "ok"
