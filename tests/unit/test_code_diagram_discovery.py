"""How an agent finds code.diagram: no curated listing carries it, so the listed
code.callers names it in its first sentence, and loom_op routes it by name."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import CURATED_TOOLSETS, op_toolsets
from server.transport.mcp_descriptions import CODING_TOOL_DESCRIPTIONS, TOOL_DESCRIPTIONS
from server.transport.mcp_op import _purpose, reachable

ROOT = Path(__file__).resolve().parents[2]


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]


def test_the_first_sentence_of_code_callers_points_at_the_diagram():
    first = _first_sentence(TOOL_DESCRIPTIONS["code.callers"])
    assert "code.diagram" in first and "Mermaid" in first


def test_the_first_sentence_of_both_code_impact_texts_points_at_the_change_diagram():
    for text in (TOOL_DESCRIPTIONS["code.impact"], CODING_TOOL_DESCRIPTIONS["code.impact"]):
        first = _first_sentence(text)
        assert "code.diagram kind=change" in first and "Mermaid" in first, text


def test_code_diagram_is_on_no_curated_listing_and_loom_op_routes_it():
    op = OPERATIONS_BY_NAME["code.diagram"]
    assert op.maturity == "experimental" and op.read_only
    assert not set(op_toolsets("code.diagram")) & CURATED_TOOLSETS
    for toolset in sorted(CURATED_TOOLSETS):
        assert reachable(op, toolset), toolset


def test_its_description_says_what_it_draws_and_to_paste_the_text_unchanged():
    text = TOOL_DESCRIPTIONS["code.diagram"]
    assert _purpose(OPERATIONS_BY_NAME["code.diagram"]) == (
        "Draw a Mermaid diagram of code from the index."
    )
    assert "Paste `mermaid` unchanged inside a ```mermaid code block" in text
    assert "kind=module" in text and "calls:" in text
    assert "change:" in text and "`pr_number`" in text and "`diff`" in text
    assert "`unplaced`" in text


def test_the_diagram_package_calls_no_model_provider():
    for path in sorted((ROOT / "server/code/app/diagram").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = {
            node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        } | {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
        assert not {m for m in imported if "providers" in m or "llm" in m}, path.name
