"""No two surfaces carry one tool name.

A framework can mount the SDK tool helper beside the MCP listing, so a helper tool
named like a registry tool would leave the model two tools of one name that do
different things. The registry (`index_by_name`) already refuses two ops with one
tool name; this adds the hand-written MCP tools, the former names MCP still answers,
and the Python, TypeScript and Rust tool helpers.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from pathlib import Path

import pytest
from loom.code_tools import CODE_TOOL_SPEC
from loom.tools import LOOM_TOOL_SPECS, UPDATE_TOOL_SPEC

from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import MCP_TOOLSETS, SYNTHETIC_TOOL_OPS
from server.transport.mcp_op import RENAMED_TOOLS, TOOLS_BY_NAME
from server.transport.mcp_schemas import SCHEMA_PROFILES
from server.transport.mcp_tools import SYNTHETIC_TOOL_NAMES, _tools_descriptor

ROOT = Path(__file__).resolve().parents[2]
TS_TOOL_FILES = (ROOT / "sdk/typescript/src/tools.ts", ROOT / "sdk/typescript/src/code-tools.ts")
RUST_SPECS = ROOT / "sdk/rust/src/tool_specs.json"
# A tool spec's name in the TypeScript helper: `name: "loom_..."`.
_TS_TOOL_NAME = re.compile(r'\bname: "(loom_[a-z_]+)"')


def sdk_helper_names() -> dict[str, set[str]]:
    """Each SDK's tool helper names. The helpers are one surface in three languages, so
    a name they share counts once."""
    return {
        "python": {s["name"] for s in (*LOOM_TOOL_SPECS, CODE_TOOL_SPEC, UPDATE_TOOL_SPEC)},
        "typescript": {n for f in TS_TOOL_FILES for n in _TS_TOOL_NAME.findall(f.read_text())},
        "rust": {s["name"] for s in json.loads(RUST_SPECS.read_text())},
    }


def names_by_surface() -> dict[str, list[str]]:
    """Every tool name each surface carries. A synthetic tool that serves an op is that
    op's registry tool, so it is counted once."""
    served = {OPERATIONS_BY_NAME[name].mcp_tool_name for name in SYNTHETIC_TOOL_OPS}
    return {
        "registry": [op.mcp_tool_name for op in ALL_OPERATIONS],
        "synthetic": sorted(SYNTHETIC_TOOL_NAMES - served),
        "former": list(RENAMED_TOOLS),
        "sdk helper": sorted(set().union(*sdk_helper_names().values())),
    }


def duplicates(surfaces: dict[str, list[str]]) -> list[str]:
    counts = Counter(name for names in surfaces.values() for name in names)
    return sorted(name for name, n in counts.items() if n > 1)


def test_no_two_surfaces_share_a_tool_name():
    assert duplicates(names_by_surface()) == []


def test_the_checker_finds_a_seeded_duplicate():
    surfaces = names_by_surface()
    surfaces["sdk helper"] = [*surfaces["sdk helper"], "loom_fetch"]
    assert duplicates(surfaces) == ["loom_fetch"]


def _listings() -> dict[tuple[str, str], set[str]]:
    async def names(toolset: str, profile: str) -> set[str]:
        return {t["name"] for t in await _tools_descriptor(toolset=toolset, schema_profile=profile)}

    return {
        (toolset, profile): asyncio.run(names(toolset, profile))
        for toolset in (*MCP_TOOLSETS, "coding+tracker")
        for profile in SCHEMA_PROFILES
    }


def test_a_former_name_answers_as_its_tool_and_is_listed_nowhere():
    fetch = OPERATIONS_BY_NAME["knowledge.get"]
    assert fetch.mcp_tool_name == "loom_fetch"
    assert TOOLS_BY_NAME["loom_knowledge_get"] is fetch
    for old, op in RENAMED_TOOLS.items():
        assert TOOLS_BY_NAME[old] is OPERATIONS_BY_NAME[op]
        assert old != OPERATIONS_BY_NAME[op].mcp_tool_name
    listings = _listings()
    for (toolset, profile), listed in listings.items():
        assert not listed & set(RENAMED_TOOLS), (toolset, profile)
    for toolset in ("all", "readonly", "assistant"):
        assert "loom_fetch" in listings[toolset, "standard"], toolset


@pytest.mark.parametrize("sdk", ["python", "typescript", "rust"])
def test_the_sdk_helper_offers_the_parked_text_tool_by_its_name(sdk: str):
    assert "loom_read_parked" in sdk_helper_names()[sdk]
