"""`client:<client>:node`: the doctor finds the Node each installed plugin's
hooks and MCP header helper get in that client's environment (Claude Code:
the `node` on its PATH; Codex: the plugin's own launcher), or why there is
none."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import server.cli.doctor_client as dc

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "integrations" / "claude-code-plugin" / "bin" / "loom-node"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home on macOS whose GUI PATH holds no Node of the host's; the Codex
    launcher's fixed directories are switched off in `_checks`."""
    monkeypatch.setattr(dc, "GUI_PATH", str(tmp_path / "gui-path"))
    monkeypatch.setattr(dc, "DARWIN", True)
    monkeypatch.setitem(dc._CLAUDE_MANAGED_DIRS, sys.platform, tmp_path / "managed")
    monkeypatch.setitem(dc._CLAUDE_MDM_DIRS, sys.platform, tmp_path / "mdm")
    _settings(tmp_path, {})
    return tmp_path


def _settings(home: Path, env: dict[str, str]) -> None:
    (home / ".claude").mkdir(exist_ok=True)
    settings = {"env": env}
    (home / ".claude" / "settings.json").write_text(json.dumps(settings))


def _install(home: Path, client: str, version: str) -> Path:
    """The plugin cached, and installed (Claude Code) or enabled (Codex)."""
    bin_dir = home / client / "plugins" / "cache" / "loom" / "loom" / version / "bin"
    bin_dir.mkdir(parents=True)
    shutil.copy(LAUNCHER, bin_dir / "loom-node")
    if client == ".claude":
        hook = {"type": "command", "command": "node", "args": ["x.mjs", "Stop"]}
        (bin_dir.parent / "hooks").mkdir()
        (bin_dir.parent / "hooks" / "hooks.json").write_text(
            json.dumps({"hooks": {"Stop": [{"hooks": [hook]}]}})
        )
        install = {"scope": "user", "installPath": str(bin_dir.parent)}
        record = {"version": 2, "plugins": {"loom@loom": [install]}}
        (home / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps(record))
    else:
        (home / ".codex" / "config.toml").write_text('[plugins."loom@loom"]\nenabled = true\n')
    return bin_dir / "loom-node"


def _node(directory: Path, version: str) -> Path:
    directory.mkdir(parents=True)
    node = directory / "node"
    node.write_text(f"#!/bin/sh\necho {version}\n")
    node.chmod(0o755)
    return node


def _checks(home: Path, **env: str) -> dict[str, tuple[str, str]]:
    base = {"HOME": str(home), "PATH": "/nowhere", "LOOM_NODE_SYSTEM_DIRS": ""}
    return {name: (grade, line) for name, grade, line in dc.node_checks(home, {**base, **env})}


def test_no_installed_launcher_no_line(home: Path) -> None:
    assert _checks(home) == {}


def test_the_newest_codex_install_answers(home: Path) -> None:
    _install(home, ".codex", "1.2.10")
    _install(home, ".codex", "1.10.0")
    _install(home, ".codex", "1.2.9")
    # A newer copy without a launcher (an interrupted install) is passed over.
    _install(home, ".codex", "1.11.0").unlink()
    node = _node(home / ".volta" / "bin", "v22.1.0")
    # The newest launcher runs: an older one replaced by a stub would fail.
    for v in ("1.2.9", "1.2.10"):
        (home / ".codex/plugins/cache/loom/loom" / v / "bin/loom-node").write_text("exit 1\n")
    assert _checks(home)["client:codex:node"] == (
        dc.PASS,
        f"Loom hook runtime ready: {node} (v22.1.0)",
    )


def test_a_version_manager_node_passes_codex_but_not_claude_code(home: Path) -> None:
    _install(home, ".claude", "1.3.0")
    _install(home, ".codex", "1.3.0")
    node = _node(home / ".nvm" / "versions" / "node" / "v22.1.0" / "bin", "v22.1.0")
    checks = _checks(home)
    assert checks["client:codex:node"] == (dc.PASS, f"Loom hook runtime ready: {node} (v22.1.0)")
    grade, line = checks["client:claude-code:node"]
    assert grade == dc.FAIL
    assert line.startswith("no `node` on Claude Code's PATH.")


def test_a_node_only_on_the_shell_path_warns_for_claude_code(home: Path) -> None:
    _install(home, ".claude", "1.3.0")
    node = _node(home / "shell-only", "v24.0.0")
    grade, line = _checks(home, PATH=str(node.parent))["client:claude-code:node"]
    assert grade == dc.WARN
    assert line.startswith(f"Loom hook runtime ready: {node} (v24.0.0), but only with this shell")
    assert "set PATH in the `env` block of ~/.claude/settings.json" in line
    # With CLAUDE_CONFIG_DIR, the settings.json Claude Code reads is in that folder.
    cfg = home / ".claude"
    line = _checks(home, PATH=str(node.parent), CLAUDE_CONFIG_DIR=str(cfg))[
        "client:claude-code:node"
    ][1]
    assert f"set PATH in the `env` block of {cfg / 'settings.json'}" in line


def test_off_macos_a_shell_path_node_passes_with_no_gui_run(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(home, ".claude", "1.3.0")
    node = _node(home / "usr-local-bin", "v22.1.0")
    monkeypatch.setattr(dc, "DARWIN", False)
    assert _checks(home, PATH=str(node.parent))["client:claude-code:node"] == (
        dc.PASS,
        f"Loom hook runtime ready: {node} (v22.1.0)",
    )


def test_an_fnm_per_shell_node_is_named_by_the_directory_it_points_at(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(home, ".claude", "1.3.0")
    real = _node(home / "fnm" / "node-versions" / "v22.1.0" / "installation" / "bin", "v22.1.0")
    link = home / "fnm_multishells" / "123_456"
    link.parent.mkdir()
    link.symlink_to(real.parent.parent)
    monkeypatch.setattr(dc, "DARWIN", False)
    assert _checks(home, PATH=str(link / "bin"))["client:claude-code:node"] == (
        dc.PASS,
        f"Loom hook runtime ready: {real.resolve()} (v22.1.0)",
    )


def test_an_old_node_on_the_gui_path_warns_for_claude_code(home: Path) -> None:
    _install(home, ".claude", "1.3.0")
    node = _node(home / "shell-only", "v24.0.0")
    _node(Path(dc.GUI_PATH), "v16.20.2")
    grade, line = _checks(home, PATH=str(node.parent))["client:claude-code:node"]
    assert grade == dc.WARN
    assert "finds no Node.js 18+ as `node`" in line


def test_a_path_in_the_project_settings_counts_in_that_project(home: Path) -> None:
    _install(home, ".claude", "1.2.7")
    node = _node(home / "project-node", "v24.0.0")
    project = home / "repo"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.local.json").write_text(
        json.dumps({"env": {"PATH": str(node.parent)}})
    )
    base = {"HOME": str(home), "PATH": "/nowhere", "LOOM_NODE_SYSTEM_DIRS": ""}
    there = {n: (g, d) for n, g, d in dc.node_checks(home, base, project)}
    assert there["client:claude-code:node"] == (
        dc.PASS,
        f"Loom hook runtime ready: {node} (v24.0.0)",
    )
    elsewhere = {n: g for n, g, _ in dc.node_checks(home, base, home / "other")}
    assert elsewhere["client:claude-code:node"] == dc.FAIL


def test_a_path_in_claude_settings_counts_for_claude_code_only(home: Path) -> None:
    _install(home, ".claude", "1.2.7")
    _install(home, ".codex", "1.2.8")
    node = _node(home / "elsewhere", "v24.0.0")
    _settings(home, {"PATH": str(node.parent)})
    checks = _checks(home)
    assert checks["client:claude-code:node"] == (
        dc.PASS,
        f"Loom hook runtime ready: {node} (v24.0.0)",
    )
    grade, line = checks["client:codex:node"]
    assert grade == dc.FAIL
    assert line.startswith("loom: Node.js 18+ not found")


def test_loom_node_reaches_codex_hooks_but_not_its_header_helper(home: Path) -> None:
    _install(home, ".codex", "1.3.0")
    node = _node(home / "elsewhere", "v24.0.0")
    grade, line = _checks(home, LOOM_NODE=str(node))["client:codex:node"]
    assert grade == dc.WARN
    assert "the MCP header helper, which Codex runs without LOOM_NODE" in line


def test_a_codex_config_tomllib_cannot_read_names_no_codex_node(home: Path) -> None:
    """codex_checks reports the file; the node check reads it as no plugin on."""
    _install(home, ".codex", "1.3.0")
    (home / ".codex" / "config.toml").write_text('[plugins."loom@loom"]\nenabled = true\n[x\n')
    assert "client:codex:node" not in _checks(home)


def test_an_old_node_on_the_path_fails(home: Path) -> None:
    _install(home, ".claude", "1.3.0")
    old = _node(home / "old", "v16.20.2")
    grade, line = _checks(home, PATH=str(old.parent))["client:claude-code:node"]
    assert grade == dc.FAIL
    assert line.startswith(
        f"the `node` on Claude Code's PATH, {old} (v16.20.2), is not Node.js 18+."
    )
    assert "the MCP entry gets no token" in line and line.endswith("Fix: /loom:loom-status.")


def test_no_sh_fails_codex(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(home, ".codex", "1.3.0")
    monkeypatch.setattr(shutil, "which", lambda name, **kwargs: None)
    assert _checks(home) == {"client:codex:node": (dc.FAIL, dc._NO_SH)}


def test_on_windows_codex_is_skipped_and_claude_code_has_no_gui_run(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(home, ".claude", "1.3.0")
    _install(home, ".codex", "1.3.0")
    node = _node(home / "shell-only", "v24.0.0")
    monkeypatch.setattr(dc, "WINDOWS", True)
    monkeypatch.setattr(dc, "DARWIN", False)
    assert _checks(home, PATH=str(node.parent)) == {
        "client:claude-code:node": (dc.PASS, f"Loom hook runtime ready: {node} (v24.0.0)")
    }


def test_a_node_that_does_not_run_is_a_warning_not_a_verdict(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(home, ".claude", "1.3.0")
    node = _node(home / "bin", "v22.1.0")

    def refuse(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(subprocess, "run", refuse)
    assert _checks(home, PATH=str(node.parent))["client:claude-code:node"] == (
        dc.WARN,
        f"could not run {node}: [Errno 13] Permission denied",
    )


def test_settings_env_keeps_only_strings(home: Path) -> None:
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": None, "LOOM_NODE": "/x", "N": 0}})
    )
    assert dc._claude_settings_env(home, None) == {"LOOM_NODE": "/x"}
    assert dc.hook_override_check(home, {}, None) == []


def test_a_cache_left_after_uninstalling_or_disabling_gets_no_line(home: Path) -> None:
    _install(home, ".claude", "1.3.0")
    _install(home, ".codex", "1.3.0")
    plugins = home / ".claude" / "plugins"
    # The marketplace stays registered after `claude plugin uninstall`.
    (plugins / "known_marketplaces.json").write_text(
        json.dumps({"loom": {"repo": "ClickHouse/loom"}})
    )
    (plugins / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {}}))
    (home / ".codex" / "config.toml").write_text('[plugins."loom@loom"]\nenabled = false\n')
    assert _checks(home) == {}


def test_the_renamed_claude_plugin_is_the_install(home: Path) -> None:
    launcher = _install(home, ".claude", "1.2.228")
    record = home / ".claude" / "plugins" / "installed_plugins.json"
    record.write_text(record.read_text().replace('"loom@loom"', '"clickhouse-loom@loom"'))
    assert dc._claude_plugin_record(home) == ("clickhouse-loom@loom", launcher.parent.parent)


def test_a_renamed_install_is_told_its_own_commands(home: Path) -> None:
    launcher = _install(home, ".claude", "1.2.20")
    install = launcher.parent.parent
    record = home / ".claude" / "plugins" / "installed_plugins.json"
    record.write_text(record.read_text().replace('"loom@loom"', '"clickhouse-loom@loom"'))
    old = _node(home / "old", "v16.20.2")
    grade, line = _checks(home, PATH=str(old.parent))["client:claude-code:node"]
    assert grade == dc.FAIL and line.endswith("Fix: /clickhouse-loom:loom-status.")
    hook = {"type": "command", "command": 'sh "${CLAUDE_PLUGIN_ROOT}/bin/loom-node" x.mjs Stop'}
    (install / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [hook]}]}})
    )
    assert _checks(home)["client:claude-code:node"][1].endswith(
        "Fix: `claude plugin update clickhouse-loom@loom`."
    )
    shutil.rmtree(install)
    assert _checks(home)["client:claude-code:node"][1].endswith(
        "Fix: `claude plugin marketplace update loom && claude plugin uninstall "
        "clickhouse-loom@loom && claude plugin install clickhouse-loom@loom "
        '--config "server_url=<endpoint>"`, with a `--config` for each other option that '
        "was set, `token=…` too if one was set."
    )


def test_a_disabled_claude_code_plugin_gets_no_line(home: Path) -> None:
    _install(home, ".claude", "1.3.0")
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"loom@loom": False}})
    )
    assert _checks(home) == {}


def test_a_project_that_enables_the_plugin_gets_the_line(home: Path) -> None:
    _install(home, ".claude", "1.3.0")
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"loom@loom": False}})
    )
    project = home / "repo"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"loom@loom": True}})
    )
    base = {"HOME": str(home), "PATH": "/nowhere", "LOOM_NODE_SYSTEM_DIRS": ""}
    names = {name for name, _, _ in dc.node_checks(home, base, project)}
    assert "client:claude-code:node" in names
    elsewhere = dc.node_checks(home, base, home / "other")
    assert not any(name == "client:claude-code:node" for name, _, _ in elsewhere)


def test_the_installed_version_is_checked_not_the_newest_cached(home: Path) -> None:
    record = home / ".claude" / "plugins" / "installed_plugins.json"
    installed = _install(home, ".claude", "1.2.7")
    kept = record.read_text()
    _install(home, ".claude", "9.9.9")  # a newer cache with a real launcher
    record.write_text(kept)
    assert dc._claude_plugin_record(home) == ("loom@loom", installed.parent.parent)


def test_only_the_user_scope_install_is_checked(home: Path) -> None:
    cache = home / ".claude" / "plugins" / "cache" / "loom" / "loom"
    installs = [
        {
            "scope": "project",
            "projectPath": str(home / "repo"),
            "installPath": str(cache / "1.2.5"),
        },
        {"scope": "user", "installPath": str(cache / "1.2.6")},
    ]
    record = home / ".claude" / "plugins" / "installed_plugins.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"version": 2, "plugins": {"loom@loom": installs}}))
    assert dc._claude_plugin_record(home) == ("loom@loom", cache / "1.2.6")
    record.write_text(json.dumps({"version": 2, "plugins": {"loom@loom": installs[:1]}}))
    assert dc._claude_plugin_record(home) is None


@pytest.mark.parametrize("installs", [[{"scope": "user"}], {"scope": "user"}, [], "loom"], ids=str)
def test_a_malformed_install_record_gets_no_line(home: Path, installs: object) -> None:
    record = home / ".claude" / "plugins" / "installed_plugins.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"plugins": {"loom@loom": installs}}))
    assert _checks(home) == {}


def test_a_codex_plugin_from_before_the_launcher_is_named(home: Path) -> None:
    codex = _install(home, ".codex", "1.2.6")
    codex.unlink()
    assert _checks(home) == {
        "client:codex:node": (
            dc.WARN,
            f"the installed plugin at {codex.parent.parent} predates the Node launcher: its "
            "hooks need `node` on Codex's PATH. Fix: `codex plugin marketplace upgrade loom`.",
        ),
    }


def test_a_plugin_with_the_launcher_wiring_is_named(home: Path) -> None:
    launcher = _install(home, ".claude", "1.2.20")
    install = launcher.parent.parent
    hook = {"type": "command", "command": 'sh "${CLAUDE_PLUGIN_ROOT}/bin/loom-node" x.mjs Stop'}
    (install / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [hook]}]}})
    )
    assert _checks(home)["client:claude-code:node"] == (
        dc.WARN,
        f"the installed plugin at {install} starts its hooks through an older wiring this "
        "check does not judge. Fix: `claude plugin marketplace update loom && "
        "claude plugin uninstall loom@loom && claude plugin install clickhouse-loom@loom "
        '--config "server_url=<endpoint>"`, with a `--config` for each other option that '
        "was set, `token=…` too if one was set.",
    )
    # The managed settings keep clickhouse-loom@loom off: moving first would
    # leave no plugin, so whoever sets them comes first.
    remote = home / ".claude" / "remote-settings.json"
    remote.write_text(json.dumps({"enabledPlugins": {"clickhouse-loom@loom": False}}))
    line = _checks(home)["client:claude-code:node"][1]
    assert f"The managed settings in {remote}, which override every other settings file" in line
    assert "ask whoever sets them to turn it on, then `claude plugin marketplace update" in line


def test_an_install_that_is_not_on_disk_is_named(home: Path) -> None:
    launcher = _install(home, ".claude", "1.2.7")
    shutil.rmtree(launcher.parent.parent)
    assert _checks(home)["client:claude-code:node"] == (
        dc.WARN,
        f"the installed plugin at {launcher.parent.parent} is not on disk. Fix: "
        "`claude plugin marketplace update loom && claude plugin uninstall loom@loom && "
        "claude plugin install clickhouse-loom@loom "
        '--config "server_url=<endpoint>"`, with a `--config` for each other option that '
        "was set, `token=…` too if one was set.",
    )
    # The managed settings keep clickhouse-loom@loom off: whoever sets them first.
    remote = home / ".claude" / "remote-settings.json"
    remote.write_text(json.dumps({"enabledPlugins": {"clickhouse-loom@loom": False}}))
    line = _checks(home)["client:claude-code:node"][1]
    assert f"The managed settings in {remote}, which override every other settings file" in line
    assert "ask whoever sets them to turn it on, then `claude plugin marketplace update" in line


@pytest.mark.parametrize("settings", ["{not json", "[]", '{"enabledPlugins": []}'])
def test_unreadable_settings_do_not_hide_the_row(home: Path, settings: str) -> None:
    _install(home, ".claude", "1.3.0")
    node = _node(Path(dc.GUI_PATH), "v22.1.0")
    (home / ".claude" / "settings.json").write_text(settings)
    # Read as no settings: the row is there, and a node on the GUI PATH passes both runs.
    assert _checks(home, PATH=dc.GUI_PATH)["client:claude-code:node"] == (
        dc.PASS,
        f"Loom hook runtime ready: {node} (v22.1.0)",
    )


def test_a_pre_launcher_codex_plugin_is_named_even_without_sh(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(home, ".codex", "1.2.6").unlink()
    monkeypatch.setattr(shutil, "which", lambda name, **kwargs: None)
    grade, line = _checks(home)["client:codex:node"]
    assert grade == dc.WARN and "codex plugin marketplace upgrade loom" in line
