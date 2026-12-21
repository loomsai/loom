"""The cache sweep: under each compiler-tier cache root, a per-entry directory whose marker
names the root's tier and that no active entry names is removed once it is older than the
sweep's minimum age, and its org directory once empty; every such directory goes when the
tier is switched off on the host. Nothing is removed when the entries are not known for
sure, under a root that overlaps another or holds what Loom must not touch, under a root
another process is sweeping, or that the root's tier did not mark."""

from __future__ import annotations

import fcntl
import logging
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import mirrors, repo_registry, shards, tier_caches
from server.code.app.index.tier_caches import MARKER
from server.code.domain.index import repos
from server.code.store import index as store
from server.settings import settings
from server.workers import leader
from tests.unit.code_fixtures import repo_config

_OLD_S = mirrors._SWEEP_MIN_AGE_S + 1


def _entries(monkeypatch: pytest.MonkeyPatch, cfgs: list[Any], *, errors: int = 0) -> None:
    monkeypatch.setattr(repos, "configured_repos", lambda: list(cfgs))
    monkeypatch.setattr(repos, "config_error_count", lambda: errors)


def _registry(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] | Exception) -> None:
    class _Repo:
        async def registry_rows(self) -> list[dict[str, Any]]:
            if isinstance(rows, Exception):
                raise rows
            return rows

    monkeypatch.setattr(store, "CodeRepo", _Repo)


@pytest.fixture
def roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """Both cache roots under tmp_path, both tiers on, no entry and no registry row."""
    go, jvm = tmp_path / "gomodcache", tmp_path / "jvmcache"
    go.mkdir()
    jvm.mkdir()
    monkeypatch.setattr(settings, "code_scip_go_modcache", str(go))
    monkeypatch.setattr(settings, "code_scip_jvm_cache", str(jvm))
    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", True)
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path / "repos"))
    monkeypatch.setattr(leader, "runs_shards", lambda: False)
    _entries(monkeypatch, [])
    _registry(monkeypatch, [])
    return SimpleNamespace(go=go, jvm=jvm, tmp=tmp_path)


def _age(path: Path, seconds: float = _OLD_S) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t), follow_symlinks=False)


def _cache(root: Path, name: str, tier: str = "", *, age: float = _OLD_S) -> Path:
    """`<root>/<org>/<namespace>` (name "org/namespace") holding a file and the marker
    of `tier` (by default the root's), `age` seconds old."""
    entry = root / name
    entry.mkdir(parents=True)
    tier = tier or ("go" if root.name == "gomodcache" else "jvm")
    tier_caches.write_marker(entry, MARKER, tier, "a test cache")
    (entry / "dep.jar").write_text("x")
    _age(entry, age)
    return entry


def _cfg(namespace: str, **kw: Any) -> Any:
    return repo_config(org="o", namespace=namespace, **kw)


@pytest.mark.asyncio
async def test_removes_a_marked_unnamed_entry(roots: SimpleNamespace) -> None:
    gone = _cache(roots.jvm, "o/gone")
    assert await mirrors.sweep_caches() == [str(gone)]
    assert not gone.exists()
    assert not (roots.jvm / "o").exists()  # the org directory, once empty


@pytest.mark.asyncio
async def test_unmarked_sibling_survives(roots: SimpleNamespace) -> None:
    theirs = roots.jvm / "o" / "operator-data"
    theirs.mkdir(parents=True)
    (theirs / "keep.txt").write_text("keep")
    _age(theirs)
    assert await mirrors.sweep_caches() == []
    assert (theirs / "keep.txt").read_text() == "keep"


@pytest.mark.asyncio
async def test_org_dir_with_other_content_stays(roots: SimpleNamespace) -> None:
    gone = _cache(roots.jvm, "o/gone")
    (roots.jvm / "o" / "notes.txt").write_text("notes")
    assert await mirrors.sweep_caches() == [str(gone)]
    assert (roots.jvm / "o" / "notes.txt").read_text() == "notes"


@pytest.mark.asyncio
@pytest.mark.parametrize("planted", ["link", "directory"])
async def test_marker_must_be_a_regular_file(roots: SimpleNamespace, planted: str) -> None:
    entry = roots.jvm / "o" / "planted"
    entry.mkdir(parents=True)
    if planted == "link":
        outside = roots.tmp / "marker-elsewhere"
        outside.write_text("tier=jvm\n")
        (entry / MARKER).symlink_to(outside)
    else:
        (entry / MARKER).mkdir()
    _age(entry)
    assert await mirrors.sweep_caches() == []
    assert entry.is_dir()


@pytest.mark.asyncio
async def test_other_tiers_entry_survives(roots: SimpleNamespace) -> None:
    """Under the Go root, a directory the JVM tier marked is not the root's tier's."""
    other = _cache(roots.go, "o/x", "jvm")
    assert await mirrors.sweep_caches() == []
    assert tier_caches.marker_tier(other) == "jvm"


@pytest.mark.asyncio
async def test_removes_an_entry_after_a_job_deleted_its_marker(roots: SimpleNamespace) -> None:
    """A JVM job deletes the marker; the pass writes it again after the job (_after_pass),
    so once the entry is unconfigured the sweep still knows it as the tier's."""
    from server.code.workers import scip_jvm_delta

    cfg = _cfg("code-jvm", scip_producer="jvm")
    dirs = scip_jvm_delta.prepare_jvm_dirs(cfg, full=False)
    (dirs.entry / MARKER).unlink()  # the job
    checkout = roots.tmp / "checkout"
    (checkout / ".git").mkdir(parents=True)
    scip_jvm_delta._after_pass(dirs, checkout, cfg)
    assert tier_caches.marker_tier(dirs.entry) == "jvm"
    _age(dirs.entry)
    assert await mirrors.sweep_caches() == [str(dirs.entry)]


@pytest.mark.asyncio
async def test_overlapping_roots_not_swept(
    roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nested = roots.go / "jvm"
    monkeypatch.setattr(settings, "code_scip_jvm_cache", str(nested))
    go_entry = _cache(roots.go, "o/gone")
    nested.mkdir(exist_ok=True)
    jvm_entry = _cache(nested, "o/gone", "jvm")
    with caplog.at_level(logging.INFO, logger=mirrors.logger.name):
        assert await mirrors.sweep_caches() == []
    assert go_entry.is_dir() and jvm_entry.is_dir()
    lines = [r.getMessage() for r in caplog.records if "not swept" in r.getMessage()]
    assert len(lines) == 2
    assert any("code_scip_go_modcache" in line for line in lines)
    assert any("code_scip_jvm_cache" in line for line in lines)


@pytest.mark.asyncio
async def test_keeps_named_entry(roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _entries(monkeypatch, [_cfg("kept")])
    kept = _cache(roots.jvm, "o/kept")
    assert await mirrors.sweep_caches() == []
    assert kept.is_dir()


@pytest.mark.asyncio
async def test_keeps_registry_entry(
    roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An active registry row names its entry; an access row alone does not: that entry
    is an operator's, which names it while it is configured."""
    _registry(
        monkeypatch,
        [
            {"org": "o", "namespace": "code-r", "repo": "o/r", "active": 1, "row_kind": "page"},
            {"org": "o", "namespace": "code-a", "repo": "o/a", "active": 1, "row_kind": "access"},
        ],
    )
    kept = _cache(roots.jvm, "o/code-r")
    access = _cache(roots.jvm, "o/code-a")
    assert await mirrors.sweep_caches() == [str(access)]
    assert kept.is_dir()


@pytest.mark.asyncio
async def test_keeps_young_directory(roots: SimpleNamespace) -> None:
    young = _cache(roots.jvm, "o/young", age=10)
    assert await mirrors.sweep_caches() == []
    assert young.is_dir()


@pytest.mark.asyncio
async def test_nothing_when_entries_unknown(
    roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = _cache(roots.jvm, "o/gone")
    _entries(monkeypatch, [], errors=1)
    assert await mirrors.sweep_caches() == []
    _entries(monkeypatch, [])
    _registry(monkeypatch, RuntimeError("registry unreadable"))
    assert await mirrors.sweep_caches() == []
    assert gone.is_dir()


@pytest.mark.asyncio
async def test_removes_read_only_go_cache(roots: SimpleNamespace) -> None:
    """Go leaves its module cache read-only: 0555 directories and 0444 files."""
    gone = _cache(roots.go, "o/gone")
    module = gone / "mod" / "example.com" / "m@v1.0.0"
    module.mkdir(parents=True)
    (module / "go.mod").write_text("module example.com/m\n")
    (module / "go.mod").chmod(0o444)
    for d in (module, module.parent, module.parent.parent):
        d.chmod(0o555)
    _age(gone)
    assert await mirrors.sweep_caches() == [str(gone)]
    assert not gone.exists()


@pytest.mark.asyncio
async def test_removes_an_entry_a_job_left_unlistable(roots: SimpleNamespace) -> None:
    """A job left the entry searchable but not readable: the marker still reads, and the
    sweep sets the entry back to 0700 before it empties it."""
    gone = _cache(roots.jvm, "o/gone")
    gone.chmod(0o100)
    assert await mirrors.sweep_caches() == [str(gone)]
    assert not gone.exists()


@pytest.mark.asyncio
async def test_entry_it_cannot_remove_keeps_its_marker(
    roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A file the sweep cannot unlink (another user's, an immutable one) stops the removal
    before the marker goes, so a later round finds the entry again and removes it."""
    gone = _cache(roots.jvm, "o/gone")
    (gone / "m2").mkdir()
    (gone / "m2" / "stuck.jar").write_text("x")
    _age(gone)
    unlink = os.unlink

    def refuse(path: Any, *, dir_fd: int | None = None) -> None:
        if os.path.basename(path) == "stuck.jar":
            raise PermissionError(1, "Operation not permitted", str(path))
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", refuse)
    with caplog.at_level(logging.WARNING, logger=mirrors.logger.name):
        assert await mirrors.sweep_caches() == []
    assert f"cache sweep: {gone} not removed" in caplog.text
    assert tier_caches.marker_tier(gone) == "jvm"
    monkeypatch.setattr(os, "unlink", unlink)
    _age(gone)
    assert await mirrors.sweep_caches() == [str(gone)]
    assert not (roots.jvm / "o").exists()


@pytest.mark.asyncio
async def test_does_not_follow_links(roots: SimpleNamespace) -> None:
    outside = roots.tmp / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    gone = _cache(roots.jvm, "o/gone")
    (gone / "link").symlink_to(outside)
    _age(gone)
    marked_outside = _cache(roots.tmp, "elsewhere/marked", "jvm")
    (roots.jvm / "o" / "linked").symlink_to(marked_outside)
    assert await mirrors.sweep_caches() == [str(gone)]
    assert (outside / "keep.txt").read_text() == "keep"
    assert (roots.jvm / "o" / "linked").is_symlink()
    assert (marked_outside / "dep.jar").read_text() == "x"


@pytest.mark.asyncio
async def test_switch_off_removes_every_marked_entry(
    roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A host whose JVM tier is off runs no JVM pass, so none of its JVM caches is
    used again: each goes, named or not. The Go root, whose tier is on, keeps its own."""
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", False)
    _entries(monkeypatch, [_cfg("kept")])
    jvm = _cache(roots.jvm, "o/kept")
    go = _cache(roots.go, "o/kept")
    with caplog.at_level(logging.INFO, logger=mirrors.logger.name):
        assert await mirrors.sweep_caches() == [str(jvm)]
    assert go.is_dir()
    assert f"removed {jvm} (code_scip_jvm_delta_enabled is off on this host)" in caplog.text


@pytest.mark.asyncio
async def test_unsafe_root_is_not_swept(
    roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home = roots.tmp / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(settings, "code_scip_go_modcache", str(home))
    gone = _cache(home, "o/gone", "go")
    with caplog.at_level(logging.INFO, logger=mirrors.logger.name):
        assert await mirrors.sweep_caches() == []
    assert gone.is_dir()
    assert "not swept" in caplog.text and str(home) in caplog.text


@pytest.mark.asyncio
async def test_runs_without_self_service(
    roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    gone = _cache(roots.jvm, "o/gone")
    assert await mirrors.sweep_caches() == [str(gone)]


@pytest.mark.asyncio
async def test_both_roots(roots: SimpleNamespace) -> None:
    go = _cache(roots.go, "o/a")
    jvm = _cache(roots.jvm, "o/b")
    assert sorted(await mirrors.sweep_caches()) == sorted([str(go), str(jvm)])


@pytest.mark.asyncio
async def test_entries_another_pod_keeps_are_not_named(
    roots: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workers pod under the Postgres authority names only the entries it keeps: one
    that moved to another pod's shard, and the registry row on its mirror, are not named
    here, so their caches go; the pod's own entry stays. Outside a workers pod every
    entry is named."""
    row = {"org": "o", "namespace": "code-moved-b", "repo": "o/moved", "active": 1}
    moved = _cfg("code-moved", git_dir=repo_registry.row_git_dir(row))
    mine = _cfg("code-mine", git_dir=repo_registry.row_git_dir({"org": "o", "repo": "o/mine"}))
    _entries(monkeypatch, [moved, mine])
    _registry(monkeypatch, [row])

    async def kept(entries: list[Any]) -> list[Any]:
        return [c for c in entries if c.namespace != "code-moved"]

    shards._reset_for_tests()
    monkeypatch.setattr(settings, "code_shard_grace_s", 0)
    monkeypatch.setattr(shards, "kept", kept)
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    try:
        assert await mirrors._named_entries() == {("o", "code-mine")}
        caches = [_cache(roots.jvm, f"o/{ns}") for ns in ("code-moved", "code-moved-b")]
        mine_cache = _cache(roots.jvm, "o/code-mine")
        assert sorted(await mirrors.sweep_caches()) == sorted(map(str, caches))
        assert mine_cache.is_dir()
        monkeypatch.setattr(leader, "runs_shards", lambda: False)
        assert await mirrors._named_entries() == {
            ("o", "code-moved"),
            ("o", "code-mine"),
            ("o", "code-moved-b"),
        }
    finally:
        shards._reset_for_tests()


@pytest.mark.asyncio
async def test_lock_held_elsewhere_skips_root(roots: SimpleNamespace) -> None:
    """Another process sweeping the JVM root holds its lock: this one leaves that root
    alone and still sweeps the Go root."""
    jvm = _cache(roots.jvm, "o/gone")
    go = _cache(roots.go, "o/gone")
    fd = os.open(roots.jvm / ".sweep-lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert await mirrors.sweep_caches() == [str(go)]
    finally:
        os.close(fd)
    assert jvm.is_dir()
    assert stat.S_ISREG(os.lstat(roots.jvm / ".sweep-lock").st_mode)
