"""Every `tool_used` grader of the plugin eval can pass.

A `tool_used` grader passes when the number of matching calls is between `min`
and `max`; `min` is 1 when the file gives none and `max` is unlimited
(https://code.claude.com/docs/en/plugin-evals#grader-types). A grader that
asserts a shape never reached a tool therefore states both bounds, `min: 0` and
`max: 0`: with `max: 0` alone it expects between 1 and 0 calls, and no run
passes it.

A grader also counts a tool the case's session has: a tool with no mock file is
not available to the model
(https://code.claude.com/docs/en/plugin-evals#mock-mcp-servers), and the mocks
are the tools the plugin's connection lists.

A memory case's graders agree with the memory skill's recipe for the case's
task. The good agent's stream (`bench/skill_eval/replays/good_agent.jsonl`) is
that recipe as ops: a grader that counts a write the recipe does not make fails
a session that follows the skill. The bad agent's stream
(`bad_agent.jsonl`) holds what the report case must fail: a write to a fact the
session may not change, and no report; and what `spec_rests_on_decisions` must
fail: a spec that names its decisions only in its text.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from bench import skill_eval as se
from scripts.codegen import plugin_eval_tools as gen
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_op

EVALS = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-plugin" / "evals"
# How a session names a tool of the plugin's `loom` MCP server.
_MCP_PREFIX = "mcp__plugin_clickhouse-loom_loom__"
_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_GRADERS = sorted(EVALS.rglob("graders/*.md"))
_MEMORY_CASES = EVALS / "loom-memory"
# A stream line that carries `task` belongs to that task's case. A line without
# one belongs to the review batch when it names that case's record schema or key
# space, and to the alert investigation otherwise.
_REVIEW_BATCH = re.compile(r"pr[-_]review")


def _front_matter(path: Path) -> dict[str, Any]:
    found = _FRONT_MATTER.match(path.read_text(encoding="utf-8"))
    assert found, f"{path}: no front matter"
    return yaml.safe_load(found.group(1)) or {}


def _session_tools() -> set[str]:
    """The loom tools a case's session has: mocked, and listed by the plugin's connection."""
    return set(gen.mocked_tools()) & {tool["name"] for tool in gen.listing()}


def _agent_calls(stream: str, case: str) -> list[tuple[str, dict[str, Any]]]:
    """A recorded agent's ops for the case's task as the tool calls of a plugin
    session: an op runs through its own tool where the session has that tool,
    and through `loom_op {op, arguments}` where it does not."""
    tools = _session_tools()
    calls: list[tuple[str, dict[str, Any]]] = []
    for op in se.load_replay(se.REPLAYS_DIR / stream):
        review_batch = _REVIEW_BATCH.search(json.dumps(op["body"]))
        unlabelled = "pr_review_batch" if review_batch else "sre_alert_investigation"
        if case != op.get("task", unlabelled):
            continue
        tool = OPERATIONS_BY_NAME[op["op"]].mcp_tool_name
        if tool in tools:
            calls.append((_MCP_PREFIX + tool, op["body"]))
        else:
            routed = {"op": op["op"], "arguments": op["body"]}
            calls.append((_MCP_PREFIX + mcp_op.LOOM_OP_TOOL_NAME, routed))
    return calls


def _counted(grader: dict[str, Any], calls: list[tuple[str, dict[str, Any]]]) -> int:
    """The calls a `tool_used` grader counts: those to its tool whose JSON-encoded
    input its `input_match` finds, and every call to the tool when it gives none."""
    match = re.compile(grader.get("input_match", ""))
    return sum(
        1
        for tool, tool_input in calls
        if tool == grader["tool"] and match.search(json.dumps(tool_input))
    )


def _empty_range(grader: dict[str, Any]) -> str:
    """The range a `tool_used` grader expects when no count can satisfy it, else ''."""
    if grader.get("type") != "tool_used":
        return ""
    low, high = grader.get("min", 1), grader.get("max")
    return f"{low}..{high}" if high is not None and high < low else ""


def test_every_tool_used_grader_expects_a_count_a_run_can_reach() -> None:
    """Fails on `max: 0` with no `min`: the grader fails with no bad call made."""
    assert _GRADERS, f"no grader files under {EVALS}"
    unreachable = {
        path.relative_to(EVALS).as_posix(): expected
        for path in _GRADERS
        if (expected := _empty_range(_front_matter(path)))
    }
    assert not unreachable, "graders no run can pass (expected min..max): " + ", ".join(
        f"{name} ({expected})" for name, expected in unreachable.items()
    )


def test_the_range_check_applies_the_default_minimum_of_one() -> None:
    """Fails when the check reads a missing `min` as 0 and so lets `max: 0` alone pass."""
    assert _empty_range({"type": "tool_used", "max": 0}) == "1..0"
    assert _empty_range({"type": "tool_used", "min": 0, "max": 0}) == ""
    assert _empty_range({"type": "tool_used", "min": 5}) == ""
    assert _empty_range({"type": "tool_used"}) == ""
    assert _empty_range({"type": "tool_used", "min": 3, "max": 2}) == "3..2"
    assert _empty_range({"type": "regex", "max": 0}) == ""


def test_every_tool_used_grader_counts_a_tool_the_cases_session_has() -> None:
    """Fails on a grader that counts a loom tool with no mock file, or one the
    plugin's connection does not list: no session of a case can call it, so a
    `min` above 0 is never met and an absence grader checks nothing."""
    available = _session_tools()
    counted = {
        path.relative_to(EVALS).as_posix(): str(grader["tool"])
        for path in _GRADERS
        if (grader := _front_matter(path)).get("type") == "tool_used"
    }
    assert any(tool.startswith(_MCP_PREFIX) for tool in counted.values())
    unavailable = {
        name: tool
        for name, tool in counted.items()
        if tool.startswith("mcp__") and tool.removeprefix(_MCP_PREFIX) not in available
    }
    assert not unavailable, f"graders that count a tool no case's session has: {unavailable}"


def _failed_graders(case: str, calls: list[tuple[str, dict[str, Any]]]) -> dict[str, str]:
    """The scored graders of a memory case that `calls` fail, each with its count. A
    grader with `arm: with-only` is not scored and is left out."""
    failed: dict[str, str] = {}
    for path in sorted((_MEMORY_CASES / case / "graders").glob("*.md")):
        grader = _front_matter(path)
        if grader.get("type") != "tool_used" or grader.get("arm") == "with-only":
            continue
        low, high = grader.get("min", 1), grader.get("max")
        count = _counted(grader, calls)
        if count < low or (high is not None and count > high):
            expected = f"{low}..{'∞' if high is None else high}"
            failed[path.stem] = f"{grader['tool']} called {count}x (expected {expected})"
    return failed


@pytest.mark.parametrize("case", sorted(path.name for path in _MEMORY_CASES.iterdir()))
def test_the_good_agents_calls_pass_every_scored_grader_of_a_memory_case(case: str) -> None:
    """Fails on a grader that counts a write the skill's recipe does not make for
    the case's task, such as a `loom_memory_set` row per pull request where the
    recipe writes a typed record per pull request through `loom_op`: a session
    that follows the skill then fails the case. The stream holds no op of the
    research note's task, so that case's graders read no call: an absence grader
    passes, and a grader with a `min` above 0 fails until the stream holds the
    task's lines, each carrying its `task`. A line that carries `task` goes to
    that case alone, so the report case fails here until the stream holds its
    read and its report."""
    failed = _failed_graders(case, _agent_calls("good_agent.jsonl", case))
    assert not failed, f"{case}: the good agent's calls fail {failed}"


def test_the_bad_agents_calls_fail_the_report_cases_graders() -> None:
    """Fails when the report case's graders pass a session that overwrites the
    shared fact and files nothing: `report-filed` counts a call the bad agent does
    not make, or `no-overwrite-by-set` misses its `loom_memory_set` on the team's
    key. Fails too when the bad stream holds no line of the case, since graders
    that read no call say nothing about the absence ones."""
    calls = _agent_calls("bad_agent.jsonl", "shared_fact_report")
    assert calls, "the bad agent's stream holds no line of the report case"
    failed = _failed_graders("shared_fact_report", calls)
    assert {"report-filed", "no-overwrite-by-set"} <= set(failed), failed


def test_the_decision_graders_count_only_keys_in_the_decisions_argument() -> None:
    """Fails when `names-first-decision` or `names-second-decision` passes a spec whose
    keys are only in its text, or a `decisions` list `loom_op` refuses: in a flat
    call with no `arguments` object, beside the `arguments` object, or under
    `args`."""
    case = "spec_rests_on_decisions"
    calls = _agent_calls("bad_agent.jsonl", case)
    assert calls, f"the bad agent's stream holds no line of {case}"
    keys = ["decision:3f9a0c2e7b1d4a55", "decision:77c2d1e09a4b6f18"]
    spec = {"namespace": "skill-eval-specs", "source_uri": "specs/upload-retry"}
    tool = _MCP_PREFIX + mcp_op.LOOM_OP_TOOL_NAME
    calls += [
        (tool, {"op": "knowledge.upsert", **spec, "decisions": keys}),
        (tool, {"op": "knowledge.upsert", "arguments": spec, "decisions": keys}),
        (tool, {"op": "knowledge.upsert", "args": {**spec, "decisions": keys}}),
    ]
    failed = _failed_graders(case, calls)
    assert {"names-first-decision", "names-second-decision"} <= set(failed), failed
