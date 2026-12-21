"""Every LLM stage literal in the server is a registered stage.

`genai.llm_stage` maps an unknown name to "other" so the metric label set
stays bounded — which also means an unregistered helper disappears from
cost and latency attribution. This test makes the
registry the source of truth: a new `llm_stage("x")`, `@staged("x")` or
`stage="x"` literal must be added to `_KNOWN_STAGES` to ship.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from server.observability import genai

ROOT = Path(__file__).resolve().parents[2] / "server"
_PATTERNS = (
    re.compile(r'llm_stage\(\s*"([A-Za-z0-9_.]+)"\s*\)'),
    re.compile(r'@staged\(\s*"([A-Za-z0-9_.]+)"\s*\)'),
    re.compile(r'\bstage\s*(?::\s*str\s*)?=\s*"([A-Za-z0-9_.]+)"'),
)


# Only these constructors use the keyword to describe a record or a candidate order.
_NOT_LLM = {
    ("last_touched", "server/code/app/why.py"): "CodeBlameRangeInput",
    ("decided", "server/tasks/app/questions.py"): "DecisionRecordInput",
    ("proposed", "server/memory/app/decision_extract.py"): "DecisionRecordInput",
}


def _record_stages(text: str, rel: str) -> set[tuple[int, int, str]]:
    """Positions of exempt keywords, so a model call in the same file still counts."""
    exempt = {name: ctor for (name, file), ctor in _NOT_LLM.items() if file == rel}
    if not exempt:
        return set()
    return {
        (kw.lineno, kw.col_offset, name)
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        for name, constructor in exempt.items()
        if node.func.id == constructor
        for kw in node.keywords
        if kw.arg == "stage"
    }


def stage_literals(root: Path = ROOT) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = str(path.relative_to(root.parent))
        ignored = _record_stages(text, rel)
        for pat in _PATTERNS:
            for m in pat.finditer(text):
                if ignored:
                    line = text.count("\n", 0, m.start()) + 1
                    start = text.rfind("\n", 0, m.start()) + 1
                    if (line, len(text[start : m.start()].encode()), m.group(1)) in ignored:
                        continue
                found.setdefault(m.group(1), []).append(rel)
    return found


def test_a_decision_stage_does_not_hide_a_model_stage(tmp_path: Path) -> None:
    target = tmp_path / "server/memory/app/decision_extract.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        'DecisionRecordInput(stage="proposed" if is_pr else value)\n'
        '_call(stage="proposed")\n'
        'with llm_stage("proposed"):\n    pass\n'
    )
    assert stage_literals(tmp_path / "server") == {
        "proposed": ["server/memory/app/decision_extract.py"] * 2
    }


def test_each_listed_non_llm_literal_is_still_in_its_file() -> None:
    for literal, rel in _NOT_LLM:
        assert f'stage="{literal}"' in (ROOT.parent / rel).read_text(), (literal, rel)


def test_every_stage_literal_is_registered() -> None:
    found = stage_literals()
    assert found, "no stage literals found — the scan is broken"
    unknown = {name: files for name, files in found.items() if name not in genai._KNOWN_STAGES}
    assert not unknown, f"stage literals not in genai._KNOWN_STAGES: {unknown}"


# Stage names built at runtime rather than written as a literal.
_BUILT = {"ask_synthesize_cheap", "ask_synthesize_mid"}  # f"ask_synthesize_{tier}" (cascade.py)
_CONSTANTS = {"bulk_contextualize"}  # chunk_context.STAGE


def test_every_registered_stage_has_a_caller() -> None:
    """A stage whose caller was retired is a dead label; drop it with the caller."""
    found = set(stage_literals())
    dead = set(genai._KNOWN_STAGES) - found - _BUILT - _CONSTANTS - {"other"}
    assert not dead, f"registered stages no server code sets: {sorted(dead)}"


def test_unknown_stage_still_collapses_to_other() -> None:
    with genai.llm_stage("not_a_registered_stage"):
        assert genai.current_stage() == "other"
    with genai.llm_stage("ask_decompose"):
        assert genai.current_stage() == "ask_decompose"


def test_query_only_classification_covers_the_decomposition_leg() -> None:
    assert "ask_decompose" in genai._QUERY_ONLY_STAGES
    # Legs that paste stored memories into the prompt stay content-class.
    for name in ("ask_deep_select", "ask_consistency", "ask_premise"):
        assert name not in genai._QUERY_ONLY_STAGES
