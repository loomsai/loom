"""scripts/codegen/wire_changelog.py's registry probe reads the operation
registry where it lives: the release notes' wire diff depends on it. The probe
runs in process here; tests/integration/test_wire_changelog_snapshot.py runs it
against an archived revision."""

from __future__ import annotations

import contextlib
import io
import json
from typing import Any

import pytest

from scripts.codegen import wire_changelog


def _probe() -> dict[str, Any]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(wire_changelog._PROBE, {})
    snapshot: dict[str, Any] = json.loads(out.getvalue())
    return snapshot


def test_the_probe_reads_the_registry() -> None:
    ops = _probe()["ops"]
    assert {"memory.set", "memory.search", "memory.get", "code.search"} <= set(ops)
    assert "memory_key" in ops["memory.set"]["request_fields"]
    assert ops["knowledge.get"]["mcp_tool"] == "loom_fetch"


def test_a_renamed_tool_is_a_change_the_release_notes_name() -> None:
    a = {"build_commit": "aaaa1111", "ops": {"knowledge.get": {"mcp_tool": "loom_knowledge_get"}}}
    b = {"build_commit": "bbbb2222", "ops": {"knowledge.get": {"mcp_tool": "loom_fetch"}}}
    d = wire_changelog.diff_snapshots(a, b)
    assert d["changed"] == {
        "knowledge.get": {"mcp_tool": {"from": "loom_knowledge_get", "to": "loom_fetch"}}
    }
    md = wire_changelog.render_markdown(d, a, b)
    assert "- `knowledge.get`: mcp_tool loom_knowledge_get → loom_fetch" in md


def test_the_probe_records_what_the_catalogue_serves() -> None:
    """Fails when the probe leaves out an attribute `_COMPARED_ATTRS` names (the diff skips
    an attribute missing on either side, so the release notes would never show it change)
    or records another value than the capability catalogue serves for it: `replays` false
    for a read, `mcp_tier` core for a synthetic tool's op."""
    from server.operations.capabilities import capability_snapshot

    probed = _probe()["ops"]
    served = capability_snapshot()["ops"]
    assert set(probed) == set(served)
    for name, spec in probed.items():
        for attr in wire_changelog._COMPARED_ATTRS:
            assert spec[attr] == served[name][attr], (name, attr)
    assert probed["search.query"]["mcp_tier"] == "core"
    assert probed["memory.set"]["replays"] is True
    assert probed["memory.get"]["replays"] is False
    assert probed["knowledge.source.worker_assign_preview"]["replays"] is False


@pytest.mark.parametrize("catalogue", ["fields_without_replays", "no_row_fields"])
def test_a_revision_whose_catalogue_serves_no_replays_records_none(
    monkeypatch: pytest.MonkeyPatch, catalogue: str
) -> None:
    """Fails when the probe records `replays` at a revision whose catalogue does not serve
    it. There the ops carry `Operation.replays` with another meaning (the gate kept no
    answer of an op that was not idempotent), so the notes to a later revision would list
    replay changes for ops whose replay did not change, and none for the writes that began
    to replay. A release cut before the catalogue served `replays` is such a revision."""
    from server.operations import capabilities, registry

    assert all(hasattr(op, "replays") for op in registry.ALL_OPERATIONS)
    if catalogue == "no_row_fields":
        monkeypatch.delattr(capabilities, "OPERATION_ROW_FIELDS")
    else:
        fields = tuple(f for f in capabilities.OPERATION_ROW_FIELDS if f != "replays")
        monkeypatch.setattr(capabilities, "OPERATION_ROW_FIELDS", fields)
    old = _probe()
    assert [name for name, spec in old["ops"].items() if "replays" in spec] == []
    monkeypatch.undo()
    new = _probe()
    assert new["ops"]["memory.set"]["replays"] is True
    assert wire_changelog.diff_snapshots(old, new)["changed"] == {}


def test_a_replay_change_is_named_in_the_release_notes() -> None:
    a = {"build_commit": "aaaa1111", "ops": {"code.draft_doc": {"replays": False}}}
    b = {"build_commit": "bbbb2222", "ops": {"code.draft_doc": {"replays": True}}}
    d = wire_changelog.diff_snapshots(a, b)
    assert d["changed"] == {"code.draft_doc": {"replays": {"from": False, "to": True}}}
    md = wire_changelog.render_markdown(d, a, b)
    assert "- `code.draft_doc`: replays False → True" in md
