"""The native memory beside Loom, as `loom doctor --client` reads it: the
Python twin of the plugins' lib/native-memory.mjs and lib/main-root.mjs, on
the fixture both read."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import server.cli.doctor_client as dc
from server.cli import native_memory as nm

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads(
    (ROOT / "integrations/claude-code-plugin/tests/fixtures/native-memory-wire.json").read_text()
)
CASES = {c["name"]: c for c in FIXTURE["cases"]}


@pytest.fixture(autouse=True)
def _no_machine_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The managed settings are the case's, never the machine's."""
    monkeypatch.setitem(dc._CLAUDE_MANAGED_DIRS, sys.platform, tmp_path / "home" / "managed")
    monkeypatch.setitem(dc._CLAUDE_MDM_DIRS, sys.platform, tmp_path / "mdm")


def _build(tmp_path: Path, case: dict[str, Any]) -> tuple[Path, Path, dict[str, str], Any]:
    """The case's tree under a fresh home: (home, start, env, fill)."""
    home = (tmp_path / "home").resolve()
    start = home / case.get("start", "work/acme")
    slug = dc._claude_project_folder(start)

    def fill(text: str) -> str:
        for token, value in (
            ("{home}", str(home)),
            ("{start}", str(start)),
            ("{slug200}", slug[:200]),
            ("{slug}", slug),
        ):
            text = text.replace(token, value)
        return text

    start.mkdir(parents=True)
    for d in case.get("dirs", []):
        (home / fill(d)).mkdir(parents=True, exist_ok=True)
    for rel, body in case.get("files", {}).items():
        path = home / fill(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(fill(body) if isinstance(body, str) else json.dumps(body))
    env = {"HOME": str(home), **{k: fill(v) for k, v in case.get("env", {}).items()}}
    return home, start, env, fill


def _state(case: dict[str, Any], home: Path, env: dict[str, str], start: Path) -> nm.NativeState:
    read = nm.codex_memory_state if case.get("client") == "codex" else nm.claude_memory_state
    return read(home, env, start)


@pytest.mark.parametrize("name", sorted(CASES))
def test_fixture_case(name: str, tmp_path: Path) -> None:
    case = CASES[name]
    home, start, env, fill = _build(tmp_path, case)
    state = _state(case, home, env, start)
    got = {
        "known": state.known,
        "enabled": state.enabled,
        "decided_kind": state.decided_kind,
        "decided_label": state.decided_label,
        "dir": nm._tilde(state.dir, home) if state.dir else "",
        "count": state.count,
        "line": nm.native_memory_line(
            state, home, mark=None, mode=nm.native_memory_mode(home, env)
        ),
    }
    want = {k: fill(v) if isinstance(v, str) else v for k, v in case["expect"].items()}
    want.pop("notice")  # the plugin's words to the person: no Python twin
    assert got == want


@pytest.mark.parametrize("name", sorted(CASES))
def test_check_is_pass_with_the_fixture_words(name: str, tmp_path: Path) -> None:
    case = CASES[name]
    home, start, env, fill = _build(tmp_path, case)
    client = case.get("client", "claude-code")
    # The client is installed: its config directory exists.
    config = (
        Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
        if client == "claude-code"
        else home / ".codex"
    )
    config.mkdir(parents=True, exist_ok=True)
    checks = [c for c in nm.native_memory_checks(home, env, start) if client in c[0]]
    line = fill(case["expect"]["line"])
    assert checks == ([(f"client:{client}:native-memory", "PASS", line)] if line else [])


def test_no_check_for_a_client_not_installed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    assert nm.native_memory_checks(home, {"HOME": str(home)}, home) == []


def _fake(out: str | None) -> Any:
    calls: list[list[str]] = []

    def run(args: list[str], cwd: Path) -> str | None:
        calls.append(args)
        return out

    run.calls = calls  # type: ignore[attr-defined]
    return run


def _tree(tmp_path: Path, *dirs: str) -> Path:
    root = tmp_path.resolve()
    for d in dirs:
        (root / d).mkdir(parents=True, exist_ok=True)
    return root


@pytest.mark.parametrize(
    "case",
    [
        "worktree",
        "subdirectory",
        "submodule",
        "no_repository",
        "no_answer_in_checkout",
        "symlinked_start_no_answer",
        "relative_common_dir",
        "relative_common_dir_missing",
        "not_two_lines",
    ],
)
def test_main_root(case: str, tmp_path: Path) -> None:
    """The cases of the plugin's main-root.test.mjs."""
    d = _tree(tmp_path)
    if case == "worktree":
        got = nm.main_root(d / "tree" / "src", run=_fake(f"{d}/main/.git\n{d}/tree"))
        assert got == nm.MainRoot(d / "main", True)
    elif case == "subdirectory":
        _tree(d, ".git", "src")
        assert nm.main_root(d / "src", run=_fake(f"../.git\n{d}")) == nm.MainRoot(d, True)
    elif case == "submodule":
        got = nm.main_root(d / "super/lib", run=_fake(f"{d}/super/.git/modules/lib\n{d}/super/lib"))
        assert got == nm.MainRoot(d / "super/lib", True)
    elif case == "no_repository":
        assert nm.main_root(d, run=_fake(None)) == nm.MainRoot(d, True)
    elif case == "no_answer_in_checkout":
        _tree(d, ".git", "src")
        assert nm.main_root(d / "src", run=_fake(None)) == nm.MainRoot(d / "src", False)
    elif case == "symlinked_start_no_answer":
        _tree(d, "repo/.git", "repo/src", "outside")
        link = d / "outside" / "link"
        link.symlink_to(d / "repo" / "src")
        assert nm.main_root(link, run=_fake(None)) == nm.MainRoot(link, False)
    elif case == "relative_common_dir":
        _tree(d, "repo/.git", "repo/src", "outside")
        link = d / "outside" / "link"
        link.symlink_to(d / "repo" / "src")
        assert nm.main_root(link, run=_fake(f"../.git\n{d}/repo")) == nm.MainRoot(d / "repo", True)
    elif case == "relative_common_dir_missing":
        _tree(d, ".git", "sub")
        for printed in ("sub/.git", "--git-common-dir"):
            got = nm.main_root(d / "sub", run=_fake(f"{printed}\n{d}"))
            assert got == nm.MainRoot(d / "sub", False), printed
    else:
        _tree(d, ".git")
        for out in (f"{d}/.git", f"{d}/.git\nrelative/top", f"{d}/.git\n{d}\nextra", ""):
            assert nm.main_root(d, run=_fake(out)) == nm.MainRoot(d, False), out


def test_git_output_not_utf8_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = bin_dir / "git"
    git.write_text("#!/bin/sh\nprintf '/tmp/\\377\\n/tmp/\\377\\n'\n")
    git.chmod(git.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    repo = _tree(tmp_path, "repo/.git") / "repo"
    assert nm._git(["rev-parse", "--git-common-dir", "--show-toplevel"], repo) is None
    assert nm.main_root(repo) == nm.MainRoot(repo, False)


@pytest.mark.parametrize(
    "case", ["default", "long_slug", "custom_dir", "dir_name_env", "codex", "root_unknown"]
)
def test_project_folder_only_for_the_default_dir(case: str, tmp_path: Path) -> None:
    """An import compares a session record's main root with this folder name
    only where the folder is the per-project default and the root is known."""
    name = {
        "default": "claude_default_two_notes",
        "long_slug": "long_slug_one_folder",
        "custom_dir": "custom_dir_in_user_settings",
        "dir_name_env": "dir_name_env",
        "codex": "codex_on_v2",
        "root_unknown": "claude_default_two_notes",
    }[case]
    home, start, env, _ = _build(tmp_path, CASES[name])
    if case == "root_unknown":
        # An empty .git: git answers "not a git repository" inside a checkout.
        (home / "work" / ".git").mkdir()
        assert not nm.main_root(start).known
        assert nm.claude_memory_state(home, env, start).project_folder == ""
        return
    state = _state(CASES[name], home, env, start)
    expected = nm.project_folder(start) if case in ("default", "long_slug") else ""
    assert state.project_folder == expected
    if case == "long_slug":
        assert len(state.project_folder) == 200


def test_mark_path_matches_the_plugin_and_reads_the_written_while_off_suffix(
    tmp_path: Path,
) -> None:
    home, start, env, _ = _build(tmp_path, CASES["claude_off_in_user_settings"])
    state = nm.claude_memory_state(home, env, start)
    digest = hashlib.sha1(f"claude-code|{state.dir}".encode()).hexdigest()[:12]
    path = nm.native_mark_path(state, home)
    assert path == home / ".loom" / "state" / f"loom-native-memory-{digest}.json"
    assert nm.native_mark(state, home) is None
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"v": 1, "enabled": False, "off_seen_ms": 10, "written_off_ms": 20}))
    line = nm.native_memory_line(state, home, mark=nm.native_mark(state, home))
    assert line.endswith("; notes were written after it was switched off")
    path.write_text(json.dumps({"v": 1, "enabled": False, "off_seen_ms": 30, "written_off_ms": 20}))
    assert "written after" not in nm.native_memory_line(
        state, home, mark=nm.native_mark(state, home)
    )


def test_mode_reads_the_variable_then_the_config_file(tmp_path: Path) -> None:
    home = tmp_path
    option = {"CLAUDE_PLUGIN_OPTION_NATIVE_MEMORY": "both"}
    assert nm.native_memory_mode(home, option) == "", "the option reaches the plugin's hooks alone"
    (home / ".loom").mkdir()
    (home / ".loom" / "config.json").write_text(json.dumps({"native_memory": "both"}))
    assert nm.native_memory_mode(home, {}) == "both"
    assert nm.native_memory_mode(home, {"LOOM_NATIVE_MEMORY": "loom"}) == ""
    assert nm.native_memory_mode(tmp_path / "x", {"LOOM_NATIVE_MEMORY": " BOTH "}) == "both"


def test_worktree_reads_the_main_folder_and_its_own_settings(tmp_path: Path) -> None:
    """A linked worktree's notes are in the main checkout's folder, and its
    settings are the start directory's: Claude Code does not read the main
    checkout's settings.local.json there."""
    home = (tmp_path / "home").resolve()
    main, tree = home / "work" / "main", home / "work" / "tree"
    main.mkdir(parents=True)
    for args in (
        ["init", "-q"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x"],
        ["worktree", "add", "-q", str(tree)],
    ):
        subprocess.run(["git", *args], cwd=main, check=True, capture_output=True)
    for d in (main, tree / "src"):
        (d / ".claude").mkdir(parents=True)
        (d / ".claude" / "settings.local.json").write_text(json.dumps({"autoMemoryEnabled": False}))
    env = {"HOME": str(home)}
    folder = home / ".claude" / "projects" / dc._claude_project_folder(main) / "memory"
    at_tree = nm.claude_memory_state(home, env, tree)
    assert (at_tree.dir, at_tree.enabled, at_tree.decided_kind) == (folder, True, "default")
    in_sub = nm.claude_memory_state(home, env, tree / "src")
    assert (in_sub.dir, in_sub.enabled, in_sub.decided_label) == (
        folder,
        False,
        "~/work/tree/src/.claude/settings.local.json",
    )


def _digest(*roots: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            st = path.stat()
            body = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
            out[str(path)] = f"{st.st_mtime_ns}:{body}"
    return out


def test_doctor_writes_no_harness_file(tmp_path: Path) -> None:
    home, start, env, _ = _build(tmp_path, CASES["claude_local_settings_win"])
    codex = home / ".codex" / "memories_v2" / "rollout_summaries"
    codex.mkdir(parents=True)
    (codex / "r.md").write_text("x")
    (home / ".codex" / "config.toml").write_text("[features]\nmemories = true\n")
    harness = (home / ".claude", home / ".codex", start / ".claude")
    before = _digest(*harness)
    assert len(nm.native_memory_checks(home, env, start)) == 2
    assert _digest(*harness) == before
    assert not (home / ".loom").exists(), "the doctor never writes the plugin's marker"
