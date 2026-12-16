"""`loom settings set` and `reset` print the warnings of a stored change and the command
that takes it back, with no server: the CLI holds the deployment's stores itself."""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

import pytest

from server.cli import settings_cmd
from server.insights.app import settings_changes

WITHHOLD = "knowledge_source_worker_copy_withhold_seconds"
DELETE = "knowledge_source_worker_copy_max_age_seconds"
FULL = "knowledge_source_sync_full_interval_seconds"
SOURCES = [
    {"org": "acme", "namespace": "fleet-scout", "name": "notes", "gap_seconds": 7200},
    {"org": "acme", "namespace": "fleet-scout", "name": "wiki", "gap_seconds": 90000},
]


def _changed(
    monkeypatch: pytest.MonkeyPatch, name: str, warnings: list[dict[str, Any]], verb: str = "set"
) -> int:
    """Run `loom settings <verb> <name>` over a change that answers `warnings`."""

    async def change(*_: Any, **__: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return {"value": 3600, "source": "override"}, warnings

    monkeypatch.setattr(settings_changes, "change", change)
    monkeypatch.setattr(
        settings_cmd, "run_connected", lambda run, **_declared: asyncio.run(run(None))
    )
    args = argparse.Namespace(settings_cmd=verb, name=name, value="3600", expect=None)
    return settings_cmd._cmd_change(args)


def test_the_command_prints_the_warning_and_the_undo_with_no_server(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a code prints other words than its own, a source or the count of the
    others is left out, the undo of a previous override is not a `set` of that value or
    the undo of any other source is not a `reset`, or a warning changes the exit status."""
    was = {"previous": 129600, "previous_source": "default"}
    shorter = {"code": "bound_shorter_than_turns", "sources": SOURCES, "more": 3}
    assert _changed(monkeypatch, WITHHOLD, [{**shorter, "setting": WITHHOLD, **was}]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"✓ set: {WITHHOLD} = 3600 (override)",
        f"! {WITHHOLD} is now shorter than the time between turns of 5 source(s):",
        "acme/fleet-scout/notes: turns 7200 s apart",
        "acme/fleet-scout/wiki: turns 90000 s apart",
        "and 3 more",
        "Copies are withheld from the next request on.",
        f"Undo: loom settings reset {WITHHOLD}",
    ]

    override = {"previous": 1209600, "previous_source": "override"}
    one = {**shorter, "sources": SOURCES[:1], "more": 0, "setting": DELETE, **override}
    assert _changed(monkeypatch, DELETE, [one]) == 0
    assert capsys.readouterr().out.splitlines()[1:] == [
        f"! {DELETE} is now shorter than the time between turns of 1 source(s):",
        "acme/fleet-scout/notes: turns 7200 s apart",
        "The next retirement pass applies the new bound.",
        f"Undo: loom settings set {DELETE} 1209600",
    ]

    reaches = {"code": "interval_reaches_bound", "setting": FULL, **was}
    assert _changed(monkeypatch, FULL, [reaches], verb="reset") == 0
    assert capsys.readouterr().out.splitlines() == [
        f"✓ reset: {FULL} = 3600 (override)",
        f"! {FULL} is now at or above a copy bound: a source that lists everything has one "
        "turn per full interval, so its copies are withheld or deleted between turns. "
        "Raise the bound first.",
        f"Undo: loom settings reset {FULL}",
    ]

    unavailable = {"code": "advice_unavailable", "setting": WITHHOLD}
    assert _changed(monkeypatch, WITHHOLD, [unavailable]) == 0
    assert capsys.readouterr().out.splitlines()[1:] == [
        "! The change is stored; the sources could not be checked."
    ]


def test_a_change_with_no_warning_prints_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a change that answers no warning prints anything past its own line."""
    assert _changed(monkeypatch, WITHHOLD, []) == 0
    out = capsys.readouterr()
    assert out.out.splitlines() == [f"✓ set: {WITHHOLD} = 3600 (override)"] and out.err == ""
