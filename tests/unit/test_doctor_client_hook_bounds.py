"""The hook bounds derive from a measured round trip; the
doctor names every hand-set override and what it does."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import server.cli.doctor_client as dc


@pytest.fixture(autouse=True)
def _no_managed_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(dc._CLAUDE_MANAGED_DIRS, sys.platform, tmp_path / "managed")
    monkeypatch.setitem(dc._CLAUDE_MDM_DIRS, sys.platform, tmp_path / "mdm")


def test_an_override_in_the_managed_settings_names_who_changes_it(tmp_path: Path) -> None:
    (tmp_path / "managed").mkdir()
    (tmp_path / "managed" / "managed-settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000"}})
    )
    ((_, _, line),) = dc.hook_override_check(tmp_path, {}, None)
    assert "ask whoever sets them" in line


def _texts(checks: list[tuple[str, str, str]]) -> list[str]:
    assert all(c[0] == "client:hook-override" and c[1] == dc.WARN for c in checks)
    return [c[2] for c in checks]


def test_no_overrides_no_lines(tmp_path: Path) -> None:
    assert dc.hook_override_check(tmp_path, {}, None) == []


def test_each_override_is_named_with_its_source_and_effect(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_SHUNT_READ_CAP": "400"}})
    )
    out = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_EXIT_MS": "3000"}, None))
    assert len(out) == 3
    exit_line = next(t for t in out if t.startswith("LOOM_HOOK_EXIT_MS=3000"))
    assert "the environment" in exit_line and "redundant" in exit_line
    timeout_line = next(t for t in out if t.startswith("LOOM_HOOK_TIMEOUT_MS=8000"))
    assert "~/.claude/settings.json env" in timeout_line
    assert "hold a tool call for 8 s" in timeout_line and "round trip" in timeout_line
    cap_line = next(t for t in out if t.startswith("LOOM_SHUNT_READ_CAP=400"))
    assert "bench arm" in cap_line and "product default" in cap_line


def test_a_bound_below_the_floor_is_named_too(tmp_path: Path) -> None:
    out = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "500"}, None))
    assert len(out) == 1 and "below the built-in floor" in out[0]


def test_an_override_in_the_project_settings_names_that_file(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000"}})
    )
    (out,) = _texts(dc.hook_override_check(tmp_path, {}, project))
    assert out.startswith("LOOM_HOOK_TIMEOUT_MS=8000")
    assert f"{project / '.claude' / 'settings.json'} env" in out
    assert dc.hook_override_check(tmp_path, {}, tmp_path / "other") == []


def test_run_from_the_home_directory_an_override_is_named_once(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000"}})
    )
    (out,) = _texts(dc.hook_override_check(tmp_path, {}, tmp_path))
    assert "~/.claude/settings.json env" in out
    # its settings.local.json is the home directory's local settings and applies
    (tmp_path / ".claude" / "settings.local.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_EXIT_MS": "3000"}})
    )
    texts = _texts(dc.hook_override_check(tmp_path, {}, tmp_path))
    assert len(texts) == 2
    assert any(str(tmp_path / ".claude" / "settings.local.json") in t for t in texts)
