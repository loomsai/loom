"""bench/read_surface.py: the read-surface replay's plan and its check.

Every case runs on the synthetic inputs under `bench/fixtures/read_surface/` (a copy in
tmp_path when a case edits one), with no server and no model call. The live listing
check runs against an httpx.MockTransport MCP endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import read_surface as rs
from bench.agent_arms import definition_sha256, tools_sha256
from bench.raw_sessions import plan_sha256

FIXTURES = Path(__file__).resolve().parents[2] / "bench" / "fixtures" / "read_surface"
MODEL = "claude-sonnet-5-5"  # priced, so the estimate bounds the budget


def _inputs(tmp_path: Path) -> Path:
    """A copy of the fixture inputs a case may edit."""
    return Path(shutil.copytree(FIXTURES, tmp_path / "inputs"))


def _edit_json(path: Path, edit: Any) -> None:
    data = json.loads(path.read_text())
    edit(data)
    path.write_text(json.dumps(data))


def _argv(out: Path, *extra: str, inputs: Path = FIXTURES, margin: bool = True) -> list[str]:
    """A `plan` command line on `inputs`, at a 7-point margin unless `margin` is off."""
    return [
        "plan",
        "--items",
        str(inputs / "items.jsonl"),
        "--cohorts",
        str(inputs / "cohorts.json"),
        "--model",
        MODEL,
        "--judge-model",
        MODEL,
        "--out",
        str(out),
        *(["--margin-pp", "7"] if margin else []),
        *([] if "--budget" in extra else ["--budget", "400"]),
        *extra,
    ]


def _plan_args(inputs: Path = FIXTURES, *extra: str) -> argparse.Namespace:
    return rs.parser().parse_args(_argv(inputs / "plan.json", *extra, inputs=inputs))


def _build(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    return rs.build_plan(rs.load_items(args.items), rs.load_cohorts(args.cohorts), args)


def _plan(inputs: Path = FIXTURES, *extra: str) -> tuple[dict[str, Any], list[str]]:
    return _build(_plan_args(inputs, *extra))


def _check(
    plan: dict[str, Any],
    inputs: Path = FIXTURES,
    given: dict[str, Any] | None = None,
    live: dict[str, rs.LiveListing] | None = None,
) -> list[str]:
    items, cohorts = rs.load_items(inputs / "items.jsonl"), rs.load_cohorts(inputs / "cohorts.json")
    return rs.check(plan, given or {}, items, cohorts, live)


def _ok_plan() -> dict[str, Any]:
    plan, lines = _plan()
    assert lines == []
    return plan


def _moved(entry: str) -> str:
    return (
        f"plan: {entry} at this checkout differs from the plan's; the plan was edited, or the "
        "prompt, limits, prices, items, cohort file, listings, recordings or A5 record changed "
        "since it was written; write the plan again at this checkout"
    )


def test_plan_writes_plan_and_ids_and_holds_out_a_share_of_each_stratum(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = tmp_path / "a" / "plan.json", tmp_path / "b" / "plan.json"
    for out in (first, second):
        assert rs.main(_argv(out)) == 0
    assert first.with_suffix(".ids").read_text().split() == json.loads(first.read_text())["items"]
    plans = [json.loads(p.read_text()) for p in (first, second)]
    assert plan_sha256(plans[0]) == plan_sha256(plans[1])
    assert f"sha256 {plan_sha256(plans[0])}" in capsys.readouterr().out
    plan = plans[0]
    assert len(plan["items"]) == 12 and plan["arms"] == ["a0", "a5", "b"]
    assert plan["trials"] == 3 and plan["gate"]["repeats"] == 3 and plan["gate"]["margin_pp"] == 7
    assert plan["judge"] == {"harness": "longmemeval", "model": MODEL}
    for ids in plan["strata"].values():
        held = [i for i in ids if i in plan["hold_out"]]
        assert held == ids[: math.ceil(0.3 * len(ids))]
    assert plan["aa_items"] == []
    with_aa, _ = _plan(FIXTURES, "--arms", "a0,a5,b,aa")
    assert with_aa["aa_items"] == with_aa["items"][:3]  # 0.2 of 12, rounded up
    # A plan this checkout wrote passes its check.
    assert _check(plan) == []


def test_a_plan_without_a_margin_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "plan.json"
    assert rs.main(_argv(out, margin=False)) == 2
    assert capsys.readouterr().err.splitlines() == [
        "plan: no margin; pass --margin-pp with the margin the claim is tested at, in points "
        "(7, or 5 for the tighter claim); a plan has no default"
    ]
    assert not out.exists() and not out.with_suffix(".ids").exists()
    plan = _ok_plan()
    del plan["gate"]["margin_pp"]
    assert _check(plan) == [
        "plan: the plan states no margin; write it again with --margin-pp",
        _moved("gate"),
    ]


def test_check_refuses_a_plan_the_checkout_no_longer_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = _inputs(tmp_path)
    plan, _ = _plan(inputs)
    cohorts = ("coding_agent", "framework_agent")

    monkeypatch.setattr(rs, "SYSTEM_PROMPT", rs.SYSTEM_PROMPT + " Be brief.")
    # Every arm's system prompt opens with it, so each cohort's arm hashes move too.
    assert _check(plan, inputs) == [
        _moved("system_prompt_sha256"),
        *(_moved(f"cohort {c} arm_system_sha256") for c in cohorts),
    ]
    monkeypatch.undo()

    def describe(data: dict[str, Any]) -> None:
        data["tools"][3]["description"] = "Find a person's account id."

    _edit_json(inputs / "per_system.json", describe)
    # tickets_find_user is in both cohorts' residual set, so B's hash moves with it.
    assert _check(plan, inputs) == [
        _moved(f"cohort {c} {entry}")
        for c in cohorts
        for entry in ("per_system_sha256", "b_tools_sha256")
    ]
    shutil.copy(FIXTURES / "per_system.json", inputs / "per_system.json")

    recordings = (inputs / "recordings.jsonl").read_text().splitlines()
    recordings[0] = recordings[0].replace("420", "421")
    (inputs / "recordings.jsonl").write_text("\n".join(recordings) + "\n")
    assert _check(plan, inputs) == [_moved(f"cohort {c} recordings_sha256") for c in cohorts]


def test_a_cutover_listing_other_than_arm_bs_is_refused(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)

    def move(data: dict[str, Any]) -> None:
        data["cohorts"]["coding_agent"]["cutover_listing"] = "cutover_context_moved.json"

    _edit_json(inputs / "cohorts.json", move)
    recorded = rs.load_cohorts(inputs / "cohorts.json")["coding_agent"]
    _, lines = _plan(inputs)
    assert lines == [
        f"plan: cohort coding_agent: arm B's listing {recorded.recorded.sha256[:12]} differs "
        f"from the listing the cohort mounts at cutover (coding-agent-mcp, "
        f"{recorded.cutover.sha256[:12]}): changed loom_query"
    ]
    # A plan written before the cutover listing moved is refused at check, naming both.
    plan, _ = _plan(FIXTURES)
    lines = _check(plan, inputs)
    assert any("mounts at cutover (coding-agent-mcp" in line for line in lines)
    assert any("cohort coding_agent cutover_listing_sha256 at this checkout" in ln for ln in lines)


def test_arm_b_is_the_recorded_listing_plus_its_residual_writes(tmp_path: Path) -> None:
    plan = _ok_plan()
    entry = plan["cohorts"]["coding_agent"]
    assert entry["b_tools"] == [
        "mcp__loom__loom_search",
        "mcp__loom__loom_fetch",
        "mcp__loom__loom_query",
        "mcp__loom__loom_op",
        "tickets_comment",
        "tickets_find_user",
    ]
    # Behind tool search only the tools the server loads upfront are offered.
    assert entry["b_offered"] == ["mcp__loom__loom_search", "mcp__loom__loom_fetch"]
    listing = json.loads((FIXTURES / "listing_context.json").read_text())["tools"]
    per_system = {
        t["name"]: t for t in json.loads((FIXTURES / "per_system.json").read_text())["tools"]
    }
    residual = [
        {k: per_system[n][k] for k in ("name", "description", "input_schema")}
        for n in ("tickets_comment", "tickets_find_user")
    ]
    assert entry["b_tools_sha256"] == definition_sha256([*listing, *residual])

    edited = json.loads(json.dumps(plan))
    edited["cohorts"]["coding_agent"]["b_tools"].append("tickets_search")
    assert _check(edited) == [
        _moved("cohort coding_agent b_tools"),
        "plan: cohort coding_agent: arm B lists tickets_search beyond the cohort's recorded "
        "listing and its residual writes",
    ]

    left_out = json.loads(json.dumps(plan))
    left_out["cohorts"]["coding_agent"]["b_tools"].remove("tickets_comment")
    assert _check(left_out) == [
        _moved("cohort coding_agent b_tools"),
        "plan: cohort coding_agent: arm B leaves out tickets_comment of the cohort's recorded "
        "listing and its residual writes",
    ]

    inputs = _inputs(tmp_path)

    def read_residual(data: dict[str, Any]) -> None:
        data["cohorts"]["framework_agent"]["residual"].append("wiki_page")

    _edit_json(inputs / "cohorts.json", read_residual)
    with pytest.raises(rs.PlanInputError) as caught:
        rs.load_cohorts(inputs / "cohorts.json")
    assert str(caught.value) == (
        "cohorts: framework_agent: residual tool wiki_page is a read tool; B keeps only write "
        "and lookup tools"
    )


def test_definition_hash_reads_both_tool_forms() -> None:
    mcp = json.loads((FIXTURES / "listing_context.json").read_text())["tools"]
    model = [
        {"name": d["name"], "description": d["description"], "input_schema": d["inputSchema"]}
        for d in mcp
    ]
    assert definition_sha256(mcp) == definition_sha256(model) == tools_sha256(model)


@pytest.mark.parametrize(
    "technique, what",
    [
        ("tool_search", "tool-search configuration"),
        ("instruction", "parallel-call instruction"),
        ("reduce", "reduce path"),
    ],
)
def test_an_a5_record_missing_a_technique_is_refused(
    tmp_path: Path, technique: str, what: str
) -> None:
    inputs = _inputs(tmp_path)

    def drop(data: dict[str, Any]) -> None:
        del data["cohorts"]["framework_agent"]["a5"][technique]

    _edit_json(inputs / "cohorts.json", drop)
    _, lines = _plan(inputs)
    assert len(lines) == 1 and lines[0].startswith(
        f"plan: cohort framework_agent: A5 records no {what}; record "
    )
    plan = _ok_plan()
    del plan["cohorts"]["framework_agent"]["a5"][technique]
    assert any(f"A5 records no {what}" in line for line in _check(plan))


def test_an_a5_record_keeps_five_main_tools_and_omits_with_a_reason(tmp_path: Path) -> None:
    # The fixture omits a technique with a reason in each cohort, and passes.
    plan = _ok_plan()
    assert plan["cohorts"]["framework_agent"]["a5"]["reduce"] == {
        "omitted": "the framework's client runs no code tool"
    }
    assert plan["cohorts"]["framework_agent"]["a5"]["instruction"]["chars"] > 0
    inputs = _inputs(tmp_path)
    cohorts = inputs / "cohorts.json"

    def empty_reason(data: dict[str, Any]) -> None:
        data["cohorts"]["framework_agent"]["a5"]["reduce"] = {"omitted": " "}

    _edit_json(cohorts, empty_reason)
    with pytest.raises(rs.PlanInputError, match="a5 reduce: omitted with no reason"):
        rs.load_cohorts(cohorts)
    shutil.copy(FIXTURES / "cohorts.json", cohorts)

    def six_main_tools(data: dict[str, Any]) -> None:
        names = [t["name"] for t in json.loads((FIXTURES / "per_system.json").read_text())["tools"]]
        data["cohorts"]["coding_agent"]["a5"]["tool_search"]["main_tools"] = names[:6]

    _edit_json(cohorts, six_main_tools)
    assert _plan(inputs)[1] == ["plan: cohort coding_agent: A5 keeps 6 main tools; at most 5"]
    shutil.copy(FIXTURES / "cohorts.json", cohorts)

    def undated(data: dict[str, Any]) -> None:
        data["cohorts"]["coding_agent"]["a5"]["reduce"]["tool_type"] = "code_execution"

    _edit_json(cohorts, undated)
    assert _plan(inputs)[1] == [
        "plan: cohort coding_agent: A5 reduce path names tool type code_execution, not a dated "
        "code-execution tool type; record the provider's type or name the reduce path omitted "
        "with a reason"
    ]


class _Mcp:
    """An MCP endpoint serving one listing; `tools/list` answers 500 when `down`."""

    def __init__(self, listing: dict[str, Any], *, down: bool = False) -> None:
        self.listing = listing
        self.down = down
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "tools/list":
            if self.down:
                return httpx.Response(500)
            result: dict[str, Any] = {"tools": self.listing["tools"]}
        else:
            result = {"instructions": self.listing["instructions"]}
        answer = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        return httpx.Response(200, json=answer, headers={"mcp-session-id": "sid-1"})


def _fetch(plan: dict[str, Any], mcp: _Mcp) -> dict[str, rs.LiveListing]:
    async def go() -> dict[str, rs.LiveListing]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(mcp.handle)) as client:
            return await rs.fetch_listings(plan, "http://loom.test", "token", client=client)

    return asyncio.run(go())


def test_check_compares_the_listing_each_cohorts_client_fetches() -> None:
    plan = _ok_plan()
    served = json.loads((FIXTURES / "listing_context.json").read_text())
    mcp = _Mcp(served)
    assert _check(plan, live=_fetch(plan, mcp)) == []
    # Each cohort mounts Loom as its own client does: its endpoint query and headers.
    sent = {(r.url.query.decode(), r.headers.get("x-loom-tool-loading")) for r in mcp.requests}
    assert sent == {("toolset=coding%2Bcontext", "on-demand"), ("toolset=context", None)}

    moved = json.loads((FIXTURES / "cutover_context_moved.json").read_text())
    live = _fetch(plan, _Mcp(moved))
    recorded = plan["cohorts"]["coding_agent"]["recorded_listing_sha256"]
    assert _check(plan, live=live)[0] == (
        "plan: cohort coding_agent: the listing http://loom.test serves on "
        f"toolset=coding%2Bcontext ({definition_sha256(moved['tools'])[:12]}) differs from the "
        f"plan's recorded listing ({recorded[:12]}): changed loom_query"
    )

    lines = _check(plan, live=_fetch(plan, _Mcp(served, down=True)))
    assert lines == [
        f"plan: cohort {c}: listing fetch failed: HTTP 500 from /mcp"
        for c in ("coding_agent", "framework_agent")
    ]


def test_an_estimate_above_the_budget_and_a_flag_the_plan_sets_are_refused() -> None:
    _, lines = _plan(FIXTURES, "--budget", "1")
    assert len(lines) == 1
    assert lines[0].startswith("plan: the high estimate $") and lines[0].endswith(
        " is above the budget $1.00; raise --budget or plan fewer items, arms or trials"
    )
    plan = _ok_plan()
    assert _check(plan, given={"--trials": 5, "--model": MODEL, "--strata": list(rs.STRATA)}) == [
        "plan: --trials 5 differs from the plan (3); drop the flag, the plan sets it"
    ]


def test_a_plan_without_a_budget_is_refused() -> None:
    args = _plan_args(FIXTURES)
    args.budget = None
    assert _build(args)[1] == ["plan: no budget; pass --budget with the run's spend cap in USD"]
    plan = _ok_plan()
    plan["budget_usd"] = None
    assert _check(plan) == ["plan: the plan states no budget; write it again with --budget"]


def _unpriced(flag: str, model: str) -> str:
    return (
        f"plan: {flag} {model} has no price in server/observability/cost_accumulator.py, so "
        "the estimate cannot bound the spend; pick a priced model"
    )


@pytest.mark.parametrize("dest, flag", [("model", "--model"), ("judge_model", "--judge-model")])
def test_an_unpriced_model_cannot_bound_the_budget(dest: str, flag: str) -> None:
    args = _plan_args(FIXTURES)
    setattr(args, dest, "no-such-model")
    assert _build(args)[1] == [_unpriced(flag, "no-such-model")]


def test_check_composes_the_plan_again_and_refuses_what_plan_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan, _ = _plan(FIXTURES, "--judge-j", "0.8")
    assert _check(plan) == []
    # A hand-edited entry comes out otherwise when the plan is composed again.
    for key, value in (
        ("hold_out", []),
        ("aa_items", plan["items"][:3]),
        ("estimate_usd", [0.0, 1.0]),
    ):
        assert _check({**plan, key: value}) == [_moved(key)]
    # The refusals of `plan` apply to the plan's own entries.
    lines = _check({**plan, "budget_usd": 1.0})
    assert len(lines) == 1 and lines[0].endswith(
        " is above the budget $1.00; raise --budget or plan fewer items, arms or trials"
    )
    assert _check({**plan, "gate": {**plan["gate"], "judge_j": 0.55}}) == [
        _moved("gate"),
        "plan: judge J 0.55 is below the 0.6 floor: no gate runs below it",
    ]
    # A model the price table no longer has.
    monkeypatch.setattr(rs, "is_priced", lambda model: False)
    assert _check(plan) == [_unpriced(flag, MODEL) for flag in ("--model", "--judge-model")]


def test_a_plan_with_no_item_of_a_cohort_in_the_file_is_refused(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    rows = [json.loads(line) for line in (inputs / "items.jsonl").read_text().splitlines()]
    elsewhere = "".join(json.dumps({**r, "cohort": "elsewhere"}) + "\n" for r in rows)
    (inputs / "items.jsonl").write_text(elsewhere)
    assert _plan(inputs)[1] == [
        "plan: no item of the planned strata names a cohort of the cohort file"
    ]


def test_item_ids_are_declared_ids_of_at_most_64_characters(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    rows = [json.loads(line) for line in (inputs / "items.jsonl").read_text().splitlines()]
    rows[0]["id"] = "x" * 65
    rows[1]["id"] = "rs c02"
    (inputs / "items.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    _, lines = _plan(inputs)
    assert sorted(lines) == [
        "plan: item rs c02: not a declared id of at most 64 characters",
        f"plan: item {'x' * 65}: not a declared id of at most 64 characters",
    ]


@pytest.mark.parametrize(
    "gold, error",
    [
        ({"evidence": []}, "items: rs-c01: gold has neither answer, nuggets nor no_answer"),
        (
            {"answer": "a", "evidence": [{"namespace": "n"}]},
            "items: rs-c01: gold evidence 0 has no source_uri",
        ),
        ({"answer": "a"}, "items: rs-c01: gold has no evidence list"),
    ],
)
def test_gold_records_are_checked_at_load(tmp_path: Path, gold: Any, error: str) -> None:
    path = tmp_path / "items.jsonl"
    row = {"id": "rs-c01", "cohort": "c", "stratum": "single_fact", "question": "q", "gold": gold}
    path.write_text(json.dumps(row) + "\n")
    with pytest.raises(rs.PlanInputError) as caught:
        rs.load_items(path)
    assert str(caught.value) == error


def test_a_plan_names_its_judge_and_its_judged_set_size(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        rs.parser().parse_args(
            ["plan", "--items", "i", "--cohorts", "c", "--model", MODEL, "--out", "p"]
        )
    plan, lines = _plan(FIXTURES, "--judge-j", "0.8")
    assert lines == [] and plan["gate"]["judge_j"] == 0.8 and plan["gate"]["judged_set_min"] == 391
    _, lines = _plan(FIXTURES, "--judge-j", "0.55")
    assert lines == ["plan: judge J 0.55 is below the 0.6 floor: no gate runs below it"]


def test_check_command_prints_ok_or_every_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "plan.json"
    assert rs.main(_argv(out)) == 0
    sha = plan_sha256(json.loads(out.read_text()))
    inputs = ["--items", str(FIXTURES / "items.jsonl"), "--cohorts", str(FIXTURES / "cohorts.json")]
    capsys.readouterr()
    assert rs.main(["check", "--plan", str(out), *inputs]) == 0
    assert capsys.readouterr().out == f"plan: ok {sha}\n"
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    argv = ["check", "--plan", str(out), *inputs, "--seed", "1", "--base-url", "http://loom.test"]
    assert rs.main(argv) == 2
    assert capsys.readouterr().err.splitlines() == [
        "plan: --seed 1 differs from the plan (0); drop the flag, the plan sets it",
        "plan: --base-url needs a token in $LOOM_API_KEY",
    ]
