"""The hook bounds derive from a measured round trip; the
doctor names every hand-set override and what it does."""

from __future__ import annotations

import json
import math
import sys
import time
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
    # 3000 is no floor for the grace: the timeout in the settings file is 8000
    assert "the environment" in exit_line and "redundant" not in exit_line
    assert "exits 3000 ms after its last send" in exit_line and "the 8000 ms bound" in exit_line
    timeout_line = next(t for t in out if t.startswith("LOOM_HOOK_TIMEOUT_MS=8000"))
    assert "~/.claude/settings.json env" in timeout_line
    assert "hold a tool call for 8 s" in timeout_line and "round trip" in timeout_line
    cap_line = next(t for t in out if t.startswith("LOOM_SHUNT_READ_CAP=400"))
    assert "bench arm" in cap_line and "product default" in cap_line


@pytest.mark.parametrize("raw", ["3000", "0xbb8", "3e3"])
def test_a_timeout_at_the_floor_is_not_named_redundant(tmp_path: Path, raw: str) -> None:
    # The measured bound it replaces is 5 x the round trip, so removing it can raise both
    # timers (to 5000 ms with a 1000 ms round trip).
    (out,) = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": raw}, None))
    assert out == (
        f"LOOM_HOOK_TIMEOUT_MS={raw} in the environment fixes the request bound at 3000 ms. "
        "Remove it to use the measured 3–8 s bound."
    )


@pytest.mark.parametrize(("raw", "held"), [("8500", "8.5 s"), ("3200", "3.2 s")])
def test_a_timeout_above_the_floor_names_the_hold_it_allows(
    tmp_path: Path, raw: str, held: str
) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": raw}, None))
    assert f"hold a tool call for {held}." in out


def test_a_bound_below_the_floor_is_named_too(tmp_path: Path) -> None:
    out = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "500"}, None))
    assert len(out) == 1 and "below the built-in floor" in out[0]


@pytest.mark.parametrize("name", ["LOOM_HOOK_TIMEOUT_MS", "LOOM_HOOK_EXIT_MS"])
@pytest.mark.parametrize(
    "raw", ["abc", "0", "-5", "inf", "Infinity", "nan", "1_000", "-0x10", "0x", "1e"]
)
def test_a_value_that_is_not_a_positive_number_is_named_as_ignored(
    tmp_path: Path, name: str, raw: str
) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {name: raw}, None))
    assert out.startswith(f"{name}={raw} in the environment")
    assert "not a finite positive number" in out and "hooks ignore it" in out
    assert "below the built-in floor" not in out


@pytest.mark.parametrize("name", ["LOOM_HOOK_TIMEOUT_MS", "LOOM_HOOK_EXIT_MS"])
@pytest.mark.parametrize("raw", ["\x1f500", "\x85500"])
def test_a_control_character_prefix_is_not_stripped_before_the_hooks_rule_applies(
    tmp_path: Path, name: str, raw: str
) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {name: raw}, None))
    assert out.startswith(f"{name}={raw!r} in the environment"), out
    assert "not a finite positive number" in out and "hooks ignore it" in out
    assert "below the built-in floor" not in out


@pytest.mark.parametrize("name", ["LOOM_HOOK_TIMEOUT_MS", "LOOM_HOOK_EXIT_MS"])
def test_a_whitespace_only_value_is_named_as_ignored_and_shown(tmp_path: Path, name: str) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {name: "   "}, None))
    assert out.startswith(f"{name}='   ' in the environment")
    assert "not a finite positive number" in out and "hooks ignore it" in out


def test_a_padded_value_is_read_and_shown_trimmed(tmp_path: Path) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": " 8000 "}, None))
    assert out.startswith("LOOM_HOOK_TIMEOUT_MS=8000 in the environment:")
    assert "hold a tool call for 8 s" in out


def test_a_blank_read_cap_is_named_as_a_bench_arm(tmp_path: Path) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {"LOOM_SHUNT_READ_CAP": "   "}, None))
    assert out.startswith("LOOM_SHUNT_READ_CAP='   ' in the environment:")
    assert "bench arm" in out


def test_an_empty_value_is_unset(tmp_path: Path) -> None:
    env = {"LOOM_HOOK_TIMEOUT_MS": "", "LOOM_HOOK_EXIT_MS": ""}
    assert dc.hook_override_check(tmp_path, env, None) == []


@pytest.mark.parametrize("name", ["LOOM_HOOK_TIMEOUT_MS", "LOOM_HOOK_EXIT_MS"])
@pytest.mark.parametrize("raw", ["0x10", "0b11"])
def test_a_radix_literal_the_hooks_read_is_not_named_as_ignored(
    tmp_path: Path, name: str, raw: str
) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {name: raw}, None))
    read = "below the built-in floor" if name == "LOOM_HOOK_TIMEOUT_MS" else "exits"
    assert read in out
    assert "not a finite positive number" not in out and "hooks ignore it" not in out


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0x10", 16),
        ("0b11", 3),
        ("0O17", 15),
        ("1e3", 1000),
        ("5.", 5),
        (".5", 0.5),
        ("+5", 5),
        (" 42 ", 42),
        ("\ufeff42", 42),
        ("\u00a042\u00a0", 42),
        ("\x1f500", math.nan),
        ("\x85500", math.nan),
        ("\t7\n", 7),
        ("", 0),
        ("Infinity", math.inf),
        ("-Infinity", -math.inf),
        ("1e999", math.inf),
        ("1_000", math.nan),
        ("-0x10", math.nan),
        ("+0x10", math.nan),
        ("0x", math.nan),
        ("0b12", math.nan),
        ("1e", math.nan),
        ("inf", math.nan),
        ("nan", math.nan),
        ("1 2", math.nan),
        ("1.", 1),
        ("1.e-3", 0.001),
        ("-.5", -0.5),
        (".", math.nan),
        ("1.5.", math.nan),
    ],
)
def test_the_hook_bound_is_parsed_as_javascript_number_parses_it(raw: str, expected: float) -> None:
    got = dc._js_number(raw)
    assert math.isnan(got) if math.isnan(expected) else got == expected


def test_a_long_run_of_digits_that_is_no_number_is_rejected_at_once() -> None:
    start = time.perf_counter()
    # Large enough that a backtracking pattern fails the bound in seconds, not minutes.
    assert math.isnan(dc._js_number("9" * 20_000 + "ms"))
    assert time.perf_counter() - start < 1


def _settings(home: Path, env: dict[str, str], name: str = "settings.json") -> None:
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude" / name).write_text(json.dumps({"env": env}))


def _exit_line(home: Path, env: dict[str, str], project: Path | None = None) -> str:
    texts = _texts(dc.hook_override_check(home, env, project))
    (line,) = (t for t in texts if t.startswith("LOOM_HOOK_EXIT_MS="))
    return line


@pytest.mark.parametrize("exit_ms", ["0xbb8", "3000"])
def test_a_grace_below_the_request_bound_is_not_redundant(tmp_path: Path, exit_ms: str) -> None:
    env = {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_HOOK_EXIT_MS": exit_ms}
    texts = _texts(dc.hook_override_check(tmp_path, env, None))
    assert len(texts) == 2
    line = next(t for t in texts if t.startswith("LOOM_HOOK_EXIT_MS="))
    assert "redundant" not in line
    assert "exits 3000 ms after its last send" in line and "the 8000 ms bound" in line
    assert "captures over a slow link are dropped" in line
    timeout_line = next(t for t in texts if t.startswith("LOOM_HOOK_TIMEOUT_MS="))
    assert "hold a tool call for 8 s" in timeout_line


def test_a_grace_equal_to_the_request_bound_is_redundant(tmp_path: Path) -> None:
    env = {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_HOOK_EXIT_MS": "8000"}
    line = _exit_line(tmp_path, env)
    assert "equals the 8000 ms grace LOOM_HOOK_TIMEOUT_MS gives without it" in line
    assert "redundant" in line


def test_a_grace_past_the_request_bound_leaves_the_requests_aborting_at_it(tmp_path: Path) -> None:
    env = {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_HOOK_EXIT_MS": "20000"}
    line = _exit_line(tmp_path, env)
    assert "stay up to 20000 ms after its last send" in line
    assert "requests still abort at the 8000 ms bound" in line
    assert "redundant" not in line


def test_a_grace_alone_is_never_redundant_at_the_floor(tmp_path: Path) -> None:
    line = _exit_line(tmp_path, {"LOOM_HOOK_EXIT_MS": "3000"})
    assert "redundant" not in line
    assert "replaces the grace the measured round trip sets (3–8 s)" in line


def test_a_grace_alone_below_the_floor_exits_before_the_measured_bound(tmp_path: Path) -> None:
    line = _exit_line(tmp_path, {"LOOM_HOOK_EXIT_MS": "2500"})
    assert "exits 2500 ms after its last send" in line
    assert "the measured 3–8 s bound" in line and "redundant" not in line


def test_a_grace_alone_past_the_measured_bound_stays_up_longer(tmp_path: Path) -> None:
    line = _exit_line(tmp_path, {"LOOM_HOOK_EXIT_MS": "20000"})
    assert "stay up to 20000 ms after its last send" in line
    assert "requests still abort at the measured 3–8 s bound" in line


def test_a_grace_beside_an_ignored_timeout_is_judged_against_the_measured_bound(
    tmp_path: Path,
) -> None:
    env = {"LOOM_HOOK_TIMEOUT_MS": "abc", "LOOM_HOOK_EXIT_MS": "5000"}
    texts = _texts(dc.hook_override_check(tmp_path, env, None))
    timeout_line = next(t for t in texts if t.startswith("LOOM_HOOK_TIMEOUT_MS="))
    assert "not a finite positive number" in timeout_line
    exit_line = next(t for t in texts if t.startswith("LOOM_HOOK_EXIT_MS="))
    assert "replaces the grace the measured round trip sets" in exit_line
    assert "redundant" not in exit_line


def test_a_timeout_in_a_settings_file_bounds_a_grace_in_the_environment(tmp_path: Path) -> None:
    _settings(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "8000"})
    line = _exit_line(tmp_path, {"LOOM_HOOK_EXIT_MS": "8000"})
    assert "equals the 8000 ms grace LOOM_HOOK_TIMEOUT_MS gives without it" in line


def test_the_settings_timeout_bounds_a_grace_whatever_source_holds_it(tmp_path: Path) -> None:
    # A settings `env` entry replaces the value inherited from the shell, and a later
    # file replaces an earlier one: 8000 ms from the project beats 6000 ms and 4000 ms.
    project = tmp_path / "repo"
    _settings(project, {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_HOOK_EXIT_MS": "5000"})
    _settings(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "4000"})
    line = _exit_line(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "6000"}, project)
    assert "exits 5000 ms" in line and "the 8000 ms bound" in line


def test_a_later_settings_file_timeout_bounds_a_grace_in_an_earlier_one(tmp_path: Path) -> None:
    # The grace's own file sets the same timeout, but the later file's 4000 ms is the one the
    # hooks read, so removing the grace would lower it to 4000 ms: not redundant.
    _settings(tmp_path, {"LOOM_HOOK_EXIT_MS": "8000", "LOOM_HOOK_TIMEOUT_MS": "8000"})
    project = tmp_path / "repo"
    _settings(project, {"LOOM_HOOK_TIMEOUT_MS": "4000"}, "settings.local.json")
    line = _exit_line(tmp_path, {}, project)
    assert "redundant" not in line
    assert "stay up to 8000 ms after its last send" in line and "the 4000 ms bound" in line


def test_without_one_in_its_source_the_settings_timeout_bounds_the_grace(
    tmp_path: Path,
) -> None:
    _settings(tmp_path, {"LOOM_HOOK_EXIT_MS": "9000"})
    project = tmp_path / "repo"
    _settings(project, {"LOOM_HOOK_TIMEOUT_MS": "8000"}, "settings.local.json")
    line = _exit_line(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "6000"}, project)
    assert "still abort at the 8000 ms bound" in line


def test_without_one_in_its_source_the_later_settings_file_wins(
    tmp_path: Path,
) -> None:
    project = tmp_path / "repo"
    _settings(tmp_path, {"LOOM_HOOK_EXIT_MS": "9000"})
    _settings(project, {"LOOM_HOOK_TIMEOUT_MS": "4000"})
    _settings(project, {"LOOM_HOOK_TIMEOUT_MS": "8000"}, "settings.local.json")
    line = _exit_line(tmp_path, {}, project)
    assert "still abort at the 8000 ms bound" in line


def test_a_grace_over_an_ignored_one_is_redundant_against_the_timeout(tmp_path: Path) -> None:
    # The ignored shared value leaves the grace at the 5000 ms timeout, which the local
    # value equals: redundant, but against the timeout, not the ignored entry.
    project = tmp_path / "repo"
    _settings(project, {"LOOM_HOOK_TIMEOUT_MS": "5000", "LOOM_HOOK_EXIT_MS": "abc"})
    _settings(project, {"LOOM_HOOK_EXIT_MS": "5000"}, "settings.local.json")
    line = next(
        t
        for t in _texts(dc.hook_override_check(tmp_path, {}, project))
        if t.startswith("LOOM_HOOK_EXIT_MS=5000")
    )
    assert "equals the 5000 ms grace LOOM_HOOK_TIMEOUT_MS gives without it" in line
    assert "redundant" in line and "repeats" not in line


def test_in_a_session_a_shell_only_grace_can_still_be_redundant(tmp_path: Path) -> None:
    # No settings file sets the grace, so the environment holds the shell's own value and
    # removing it hides nothing.
    _settings(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "8000"})
    env = {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_HOOK_EXIT_MS": "8000", "CLAUDECODE": "1"}
    line = _exit_line(tmp_path, env)
    assert line.startswith("LOOM_HOOK_EXIT_MS=8000 in the environment")
    assert "it is redundant — remove it." in line


def test_an_ignored_value_in_the_managed_settings_names_who_changes_it(tmp_path: Path) -> None:
    (tmp_path / "managed").mkdir()
    (tmp_path / "managed" / "managed-settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_EXIT_MS": "abc"}})
    )
    ((_, _, line),) = dc.hook_override_check(tmp_path, {}, None)
    assert "not a finite positive number" in line and "ask whoever sets them" in line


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


def _lines(home: Path, env: dict[str, str], project: Path) -> dict[str, str]:
    """Each hook-override line keyed by `NAME=value` and a suffix for its source."""
    out = {}
    for text in _texts(dc.hook_override_check(home, env, project)):
        head = text.split(" env")[0]
        kind = "local" if head.endswith("settings.local.json") else "project"
        out[f"{text.split(' in ')[0]} {kind}"] = text
    return out


def _project(tmp_path: Path, shared: dict[str, str], local: dict[str, str]) -> Path:
    project = tmp_path / "repo"
    _settings(project, shared)
    _settings(project, local, "settings.local.json")
    return project


def test_a_local_grace_that_hides_a_lower_one_is_not_redundant(tmp_path: Path) -> None:
    # Removing the local 8000 ms grace leaves the shared 2000 ms one, not the 8000 ms bound.
    project = _project(
        tmp_path,
        {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_HOOK_EXIT_MS": "2000"},
        {"LOOM_HOOK_EXIT_MS": "8000"},
    )
    lines = _lines(tmp_path, {}, project)
    local = lines["LOOM_HOOK_EXIT_MS=8000 local"]
    shared = lines["LOOM_HOOK_EXIT_MS=2000 project"]
    assert "redundant" not in local
    assert (
        f"Removing it applies LOOM_HOOK_EXIT_MS=2000 in {project / '.claude' / 'settings.json'}"
        in local
    )
    assert "is overridden by LOOM_HOOK_EXIT_MS=8000" in shared
    assert "the hooks do not read it" in shared and "redundant" not in shared


def test_a_local_timeout_that_hides_a_higher_one_names_it_not_the_measured_bound(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "8000"}, {"LOOM_HOOK_TIMEOUT_MS": "3000"})
    lines = _lines(tmp_path, {}, project)
    local = lines["LOOM_HOOK_TIMEOUT_MS=3000 local"]
    assert "measured 3–8 s bound" not in local
    assert (
        f"Removing it applies LOOM_HOOK_TIMEOUT_MS=8000 in {project / '.claude' / 'settings.json'}"
        in local
    )
    assert (
        "is overridden by LOOM_HOOK_TIMEOUT_MS=3000" in lines["LOOM_HOOK_TIMEOUT_MS=8000 project"]
    )


def test_a_local_timeout_that_repeats_the_shared_one_is_redundant(tmp_path: Path) -> None:
    project = _project(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "8000"}, {"LOOM_HOOK_TIMEOUT_MS": "8000"})
    lines = _lines(tmp_path, {}, project)
    assert "it is redundant — remove it" in lines["LOOM_HOOK_TIMEOUT_MS=8000 local"]
    assert "is overridden by" in lines["LOOM_HOOK_TIMEOUT_MS=8000 project"]


def test_a_settings_timeout_overrides_the_environment_one(tmp_path: Path) -> None:
    _settings(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "8000"})
    lines = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "6000"}, None))
    env_line = next(t for t in lines if t.startswith("LOOM_HOOK_TIMEOUT_MS=6000"))
    assert "is overridden by LOOM_HOOK_TIMEOUT_MS=8000 in ~/.claude/settings.json env" in env_line
    settings_line = next(t for t in lines if t.startswith("LOOM_HOOK_TIMEOUT_MS=8000"))
    assert (
        "overridden" not in settings_line
        and "Removing it applies LOOM_HOOK_TIMEOUT_MS=6000 in the environment" in settings_line
    )


def test_an_ignored_local_grace_names_the_lower_one_removal_applies(tmp_path: Path) -> None:
    project = _project(tmp_path, {"LOOM_HOOK_EXIT_MS": "4000"}, {"LOOM_HOOK_EXIT_MS": "abc"})
    lines = _lines(tmp_path, {}, project)
    local = lines["LOOM_HOOK_EXIT_MS=abc local"]
    assert "not a finite positive number; the hooks ignore it" in local
    assert (
        f"Removing it applies LOOM_HOOK_EXIT_MS=4000 in {project / '.claude' / 'settings.json'}"
        in local
    )
    assert "is overridden by LOOM_HOOK_EXIT_MS=abc" in lines["LOOM_HOOK_EXIT_MS=4000 project"]


@pytest.mark.parametrize("marker", ["CLAUDECODE", "CLAUDE_CODE_SESSION_ID"])
def test_in_a_session_the_environment_copy_of_a_settings_value_is_not_a_line(
    tmp_path: Path, marker: str
) -> None:
    # Claude Code writes the settings value into the process environment, so the doctor run
    # from a session sees it twice; removing the entry removes the copy too.
    _settings(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "8000"})
    env = {"LOOM_HOOK_TIMEOUT_MS": "8000", marker: "1"}
    (line,) = _texts(dc.hook_override_check(tmp_path, env, None))
    assert line.startswith("LOOM_HOOK_TIMEOUT_MS=8000 in ~/.claude/settings.json env")
    assert "redundant" not in line and "the environment" not in line
    assert "hold a tool call for 8 s" in line


def test_in_a_session_an_environment_value_no_settings_file_sets_is_still_a_line(
    tmp_path: Path,
) -> None:
    _settings(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "8000"})
    env = {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_HOOK_EXIT_MS": "5000", "CLAUDECODE": "1"}
    texts = _texts(dc.hook_override_check(tmp_path, env, None))
    assert len(texts) == 2
    assert any(t.startswith("LOOM_HOOK_EXIT_MS=5000 in the environment") for t in texts)
    assert not any(t.startswith("LOOM_HOOK_TIMEOUT_MS=8000 in the environment") for t in texts)


def test_a_grace_that_repeats_the_one_below_it_is_redundant_with_no_timeout(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path, {"LOOM_HOOK_EXIT_MS": "5000"}, {"LOOM_HOOK_EXIT_MS": "5000"})
    local = _lines(tmp_path, {}, project)["LOOM_HOOK_EXIT_MS=5000 local"]
    assert f"repeats LOOM_HOOK_EXIT_MS=5000 in {project / '.claude' / 'settings.json'} env" in local
    assert "it is redundant — remove it" in local


def test_a_grace_over_a_lower_one_says_what_removal_applies_not_the_measured_bound(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path, {"LOOM_HOOK_EXIT_MS": "2000"}, {"LOOM_HOOK_EXIT_MS": "5000"})
    local = _lines(tmp_path, {}, project)["LOOM_HOOK_EXIT_MS=5000 local"]
    assert local.startswith("LOOM_HOOK_EXIT_MS=5000 in ")
    assert "sets the grace to 5000 ms. Removing it applies LOOM_HOOK_EXIT_MS=2000 in " in local
    assert "measured" not in local and "redundant" not in local


def test_a_timeout_over_a_lower_one_says_what_removal_applies_not_the_measured_bound(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "6000"}, {"LOOM_HOOK_TIMEOUT_MS": "8000"})
    local = _lines(tmp_path, {}, project)["LOOM_HOOK_TIMEOUT_MS=8000 local"]
    assert "hold a tool call for 8 s" in local
    assert ". Removing it applies LOOM_HOOK_TIMEOUT_MS=6000 in " in local
    assert "round trip measured" not in local and "redundant" not in local


def test_a_grace_equal_to_the_timeout_names_the_lower_grace_it_repeats(tmp_path: Path) -> None:
    both = {"LOOM_HOOK_EXIT_MS": "8000", "LOOM_HOOK_TIMEOUT_MS": "8000"}
    project = _project(
        tmp_path, {"LOOM_HOOK_EXIT_MS": "8000", "LOOM_HOOK_TIMEOUT_MS": "8000"}, both
    )
    local = _lines(tmp_path, {}, project)["LOOM_HOOK_EXIT_MS=8000 local"]
    assert f"repeats LOOM_HOOK_EXIT_MS=8000 in {project / '.claude' / 'settings.json'} env" in local
    assert "grace LOOM_HOOK_TIMEOUT_MS gives" not in local


def test_an_empty_value_in_a_settings_file_is_an_ignored_entry_that_shadows_lower_ones(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path, {"LOOM_HOOK_EXIT_MS": "2000"}, {"LOOM_HOOK_EXIT_MS": ""})
    lines = _lines(tmp_path, {}, project)
    local = lines["LOOM_HOOK_EXIT_MS='' local"]
    assert "'' in " in local and "is not a finite positive number; the hooks ignore it" in local
    assert (
        f"Removing it applies LOOM_HOOK_EXIT_MS=2000 in {project / '.claude' / 'settings.json'}"
        in local
    )
    assert "is overridden by LOOM_HOOK_EXIT_MS=''" in lines["LOOM_HOOK_EXIT_MS=2000 project"]


def test_in_a_session_the_lowest_settings_entry_for_a_name_is_never_redundant(
    tmp_path: Path,
) -> None:
    # Removing it can expose the shell's own value, which the session's environment hides.
    _settings(tmp_path, {"LOOM_HOOK_EXIT_MS": "8000", "LOOM_HOOK_TIMEOUT_MS": "8000"})
    texts = _texts(dc.hook_override_check(tmp_path, {"CLAUDECODE": "1"}, None))
    assert len(texts) == 2 and not any("redundant" in t for t in texts)
    assert "redundant" in _exit_line(tmp_path, {})
