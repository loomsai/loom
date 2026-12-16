"""The plugin eval's mocked tools are the tools a plugin session has, as it reads them.

A case's session gets a mocked tool with the description and input schema its entry
in `mocks/loom/_tools.json` gives, a saved `tools/list` response, and a tool with no
mock is not available to it
(https://code.claude.com/docs/en/plugin-evals#mock-mcp-servers). The mocked tools are
the `tools:` of `mocks/loom/_server.md`. A mock for a tool the plugin's connection does
not list lets the model under test call a tool no plugin user has.
`scripts/codegen/plugin_eval_tools.py` writes the file from that connection's listing
and refuses such a mock.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.codegen import plugin_eval_tools as gen

PLUGIN = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-plugin"


def _saved() -> dict[str, dict[str, Any]]:
    listing = json.loads(gen.TARGET.path.read_text(encoding="utf-8"))
    assert set(listing) == {"tools"}, "a saved tools/list response is {'tools': [...]}"
    return {tool["name"]: tool for tool in listing["tools"]}


def test_the_saved_definitions_are_what_the_transport_lists() -> None:
    """Fails when an op's description or input model changed and the file did not."""
    assert gen.TARGET.is_current(gen.render()), f"stale: run {gen.COMMAND}"


def test_every_mock_is_for_a_tool_the_plugin_connection_lists() -> None:
    """Fails on a mock for a tool a plugin session is not shown: the model under
    test would call a tool no plugin user has, and a grader could count it."""
    listed = {tool["name"] for tool in gen.listing()}
    unlisted = sorted(set(gen.mocked_tools()) - listed)
    assert not unlisted, (
        f"mocks for tools the plugin's connection does not list: {unlisted}; "
        "answer the op through loom_op, with a section in mocks/loom/_server.md"
    )


def test_the_mocked_tools_are_the_tools_the_stand_in_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the generator takes the mocked tools from somewhere other than the
    `tools:` of the stand-in: a tool it answers would be served with the runner's
    permissive placeholder in place of its description and input schema."""
    server = tmp_path / "_server.md"
    server.write_text(
        "---\ntype: agent\ntools:\n  - loom_b\n  - loom_a\n---\n\nInstructions.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(gen, "SERVER", server)
    assert gen.mocked_tools() == ["loom_a", "loom_b"]


def test_the_saved_definitions_are_the_mocked_tools_as_the_plugin_connection_lists_them() -> None:
    """Fails on a mock without its definition, on a definition without a mock, and
    on a definition that differs from the one a plugin session reads."""
    listed = {tool["name"]: tool for tool in gen.listing()}
    saved = _saved()
    assert sorted(saved) == gen.mocked_tools(), f"run {gen.COMMAND}"
    assert "loom_memory_set" in saved and "loom_op" in saved
    for name, tool in saved.items():
        assert set(tool) == {"name", "description", "inputSchema"}, name
        assert tool["description"].strip(), f"{name}: no description"
        assert tool["description"] == listed[name]["description"], name
        assert tool["inputSchema"] == listed[name]["inputSchema"], name


def test_the_connection_is_the_plugins_default_endpoint() -> None:
    """Fails when the plugin's endpoint names another listing and the generator
    still reads the old one."""
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    endpoint = manifest["userConfig"]["server_url"]["default"]
    toolset, profile = gen.CONNECTION
    assert endpoint.endswith(f"/mcp?toolset={toolset}&schema_profile={profile}")


def test_definitions_keep_three_keys_in_name_order_and_refuse_an_unlisted_mock() -> None:
    """Fails when a tool with no mock or a key other than the three gets in, when
    the order is not by name, or when a mock the listing leaves out is passed over."""
    schema = {"type": "object", "properties": {}}
    listing = [
        {"name": "b", "description": "second", "inputSchema": schema, "annotations": {}},
        {"name": "a", "description": "first", "inputSchema": schema, "_meta": {}},
        {"name": "not_mocked", "description": "x", "inputSchema": schema},
    ]
    assert gen.definitions(["b", "a"], listing) == [
        {"name": "a", "description": "first", "inputSchema": schema},
        {"name": "b", "description": "second", "inputSchema": schema},
    ]
    with pytest.raises(SystemExit, match="unlisted_tool"):
        gen.definitions(["b", "unlisted_tool"], listing)
