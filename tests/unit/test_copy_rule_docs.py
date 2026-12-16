"""The copy rule pages against the code: the table of every action on every surface
names operations, methods and commands that exist, the JSON the guide prints is the run
operation's answer, and the guide's TypeScript block is the example file."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from loom import client

from server.memory.api.models_copy_rules import CopyRuleRow, MemoryCopyRuleRunOutput
from server.operations.reach_manifest import STATIC_REACH
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from tests.unit._docs_tables import (
    cli_commands,
    cli_help,
    code_spans,
    ops_in,
    section,
    table,
    ts_methods,
)

ROOT = Path(__file__).resolve().parents[2]
FEATURE = ROOT / "docs" / "features" / "namespaces-and-sharing.md"
GUIDE = ROOT / "docs" / "guides" / "without-the-dashboard.md"
EXAMPLE = ROOT / "sdk" / "typescript" / "examples" / "copy-rule-preview-and-run" / "index.ts"

COLUMNS = [
    "Action",
    "Op and fields",
    "MCP",
    "Python SDK",
    "TypeScript SDK",
    "CLI",
    "Dashboard (Copy rules tab)",
]
ACTIONS = [
    "Save a rule (add or revise)",
    "List rules, with schedule, last run and next due time",
    "Preview",
    "Run the previewed revision (the owner)",
    "Schedule",
    "Turn a schedule off",
    "Request a run of a scheduled rule (a service account that writes the destination)",
    "Pause, resume",
    "Delete",
    "List the past previews and runs",
    "Decide a proposal a run wrote",
]
# The counts over the source that a withheld answer serves as `null`.
SOURCE_COUNTS = (
    "matched",
    "would_apply",
    "noop",
    "refused",
    "already_copied",
    "truncated",
    "reasons",
)


def _table() -> list[dict[str, str]]:
    return table(FEATURE, "#### Every action on every surface", COLUMNS)


def _ops(row: dict[str, str]) -> list[str]:
    """The operations a row's second cell names."""
    return ops_in(row["Op and fields"])


def test_the_table_has_a_row_for_each_action_and_no_empty_cell() -> None:
    rows = _table()
    assert [row["Action"] for row in rows] == ACTIONS
    for row in rows:
        for column, cell in row.items():
            assert re.search(r"[A-Za-z]{3}", cell), f"{row['Action']}: no words under {column}"


def test_every_cell_names_an_op_or_command_that_exists(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a cell claims MCP for an operation the transport refuses, says none
    for one it serves, or names a method, command or flag that does not exist."""
    for row in _table():
        action, ops = row["Action"], _ops(row)
        assert len(ops) == 1, f"{action}: one operation a row, got {ops}"
        (op,) = ops
        assert op in OPERATIONS_BY_NAME, f"{action}: {op} is not an operation"

        on_mcp = "`loom_op`" in row["MCP"]
        assert on_mcp != row["MCP"].startswith("None"), f"{action}: the MCP cell says both"
        assert on_mcp == (op not in _MCP_HIDDEN_OPS), f"{action}: {op} on MCP"
        named = re.findall(r'op="([^"]+)"', row["MCP"])
        assert set(named) <= {op}, f"{action}: the MCP cell names {named}"

        # The class of the operation's group holds the method: `AuditOps`, `MemoryOps`.
        group, _, name = op.partition(".")
        method = name.replace(".", "_")
        holder = getattr(client, f"{group.capitalize()}Ops")
        assert re.findall(r"\.(\w+)\(\.\.\.\)", row["Python SDK"]) == [method]
        assert callable(getattr(holder, method, None)), f"{action}: no Python method {method}"
        assert re.findall(r"\.(\w+)\(\.\.\.\)", row["TypeScript SDK"]) == [ts_methods()[op]]

        lines = [span for span in code_spans(row["CLI"]) if span.startswith("loom ")]
        assert lines, f"{action}: the CLI cell names no command"
        for line in lines:
            for path, flags in cli_commands(line):
                if path[0] == "call":
                    assert path == ["call", op], f"{action}: `{line}` calls another operation"
                    path = ["call"]
                printed = cli_help(path, capsys)
                for flag in flags:
                    assert re.search(rf"(?<![\w-]){flag}(?![\w-])", printed), f"`{line}`: no {flag}"

        if not row["Dashboard (Copy rules tab)"].startswith("None"):
            assert "dashboard" in STATIC_REACH[op], f"{action}: {op} has no dashboard control"


def _printed() -> list[dict[str, Any]]:
    text = section(GUIDE, "## Copy rules from a terminal")
    return [json.loads(block) for block in re.findall(r"```json\n(.*?)```", text, re.S)]


def test_the_printed_json_parses_as_the_run_answer() -> None:
    """Fails when a field of the answer is renamed, or a withheld answer is shown with a
    number in place of a count the caller may not read."""
    preview, ran, requested = _printed()
    for answer in (preview, ran, requested):
        MemoryCopyRuleRunOutput.model_validate(answer)
        assert set(answer) == set(MemoryCopyRuleRunOutput.model_fields)
        for row in answer["rows"]:
            assert set(row) == set(CopyRuleRow.model_fields)

    assert (preview["dry_run"], preview["source_counts"]) == (True, "served")
    statuses = {row["status"]: row["reason"] for row in preview["rows"]}
    assert "would_apply" in statuses and statuses.get("refused"), statuses

    assert (ran["dry_run"], ran["source_counts"]) == (False, "served")
    assert ran["applied"] == sum(row["status"] == "applied" for row in ran["rows"]) > 0

    assert (requested["dry_run"], requested["source_counts"]) == (False, "withheld")
    assert [requested[name] for name in SOURCE_COUNTS] == [None] * len(SOURCE_COUNTS)
    assert requested["rows"] and {row["status"] for row in requested["rows"]} == {"applied"}
    assert requested["applied"] == len(requested["rows"])


def test_the_guide_embeds_the_example_file() -> None:
    text = section(GUIDE, "## Copy rules from a terminal")
    (block,) = re.findall(r"```ts\n(.*?)```", text, re.S)
    assert block == EXAMPLE.read_text()
