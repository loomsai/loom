"""bench/read_surface.py run: the replay, its treatment proofs, its labels and its rows.

A run goes against one httpx.MockTransport: the model API answers each agent request
from a per-arm script (and each judge request with a verdict), the bench server's MCP
endpoint serves the fixture listing and keeps every call, and a fake ClickHouse answers
the ledger read with one row per call the endpoint received. Nothing waits on a clock:
only the run's own sleeps move it.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import shutil
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import read_surface as rs
from bench._gate import parse_calibration
from bench.agent_arms import canonical_json
from bench.agent_loop import LoopResult, RequestHead, RequestUsage, SpendLedger, ToolCall
from bench.goal_records import (
    RUN_FILES,
    CallTrace,
    LedgerRow,
    Proof,
    Row,
    TrialRecord,
    load_plan,
    load_proofs,
    read_jsonl,
    write_jsonl,
)
from bench.judge_calibration import summarize
from bench.raw_sessions import plan_sha256, sha256_text
from bench.trace_decompose import COMPONENTS, CohortFile, DefinitionCounts
from server.core.ch_names import SCHEMA, physical, qualify
from tests.unit.raw_sessions_fakes import jwt

FIXTURES = Path(__file__).resolve().parents[2] / "bench" / "fixtures" / "read_surface"
MODEL = "claude-sonnet-5-5"
BASE_URL = "http://loom.test"
CODE_TYPE = "code_execution_20260101"
CORPUS = "bench-read-surface"
GOLD_URI = "https://wiki.example.com/pages/billing-export"
ANSWER = "The data platform team owns it."
LISTING = json.loads((FIXTURES / "listing_context.json").read_text())


# ---------------------------------------------------------------- the fake world


def _arm_of(body: dict[str, Any]) -> tuple[str, str]:
    """(cohort or "", arm) a request comes from, read from what it offers: a Loom tool
    marks B, a tool search A5, neither A0; the prefix or the code tool names the cohort."""
    names = [str(t["name"]) for t in body["tools"]]
    code = any(str(t.get("type", "")).startswith("code_execution") for t in body["tools"])
    if any(n.endswith("loom_search") for n in names):
        coding = any(n.startswith("mcp__loom__") for n in names)
        return ("coding_agent" if coding else "framework_agent"), "b"
    if rs.TOOL_SEARCH in names:
        return ("coding_agent" if code else "framework_agent"), "a5"
    return "", "a0"


def _use(use_id: str, name: str, code: bool = False, **args: Any) -> dict[str, Any]:
    use: dict[str, Any] = {"type": "tool_use", "id": use_id, "name": name, "input": args}
    if code:
        use["caller"] = {"type": CODE_TYPE, "tool_id": "srv1"}
    return use


# A script answers one agent request: the blocks of its reply, from the request body and
# how many tool-result turns the conversation holds so far.
Script = Callable[[dict[str, Any], int], list[dict[str, Any]]]


def _default_script(body: dict[str, Any], turn: int) -> list[dict[str, Any]]:
    """One recorded read, from code where the arm has a reduce path, then the answer."""
    if turn:
        return [{"type": "text", "text": ANSWER}]
    cohort, arm = _arm_of(body)
    code = any(t["name"] == rs.CODE_EXECUTION for t in body["tools"])
    if arm == "b":
        prefix = "mcp__loom__" if cohort == "coding_agent" else ""
        return [_use(f"toolu_{arm}_1", prefix + "loom_search", code, query="billing export owner")]
    return [_use(f"toolu_{arm}_1", "wiki_search", code, query="billing export owner")]


class World:
    """The model API, the bench server's MCP endpoint and its ledger, in one transport."""

    def __init__(self) -> None:
        self.scripts: dict[tuple[str, str], Script] = {}
        self.agent_bodies: list[dict[str, Any]] = []
        self.judge_bodies: list[dict[str, Any]] = []
        self.judge_status = 200
        self.mcp_calls: list[dict[str, Any]] = []
        self.loom_result: dict[str, Any] = {
            "results": [{"source_uri": GOLD_URI, "text": "Owned by the data platform team."}]
        }

    def script(self, cohort: str, arm: str, script: Script) -> None:
        self.scripts[(cohort, arm)] = script

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.anthropic.com":
            return self._model(json.loads(request.content))
        return self._mcp(request)

    def _model(self, body: dict[str, Any]) -> httpx.Response:
        usage = {"input_tokens": 1000, "output_tokens": 50}
        if "tools" not in body:  # the label judge
            self.judge_bodies.append(body)
            if self.judge_status != 200:
                return httpx.Response(self.judge_status, json={"error": {"message": "bad"}})
            return httpx.Response(
                200, json={"content": [{"type": "text", "text": "yes"}], "usage": usage}
            )
        self.agent_bodies.append(body)
        turn = sum(
            1
            for m in body["messages"]
            if m["role"] == "user"
            and isinstance(m["content"], list)
            and any(b.get("type") == "tool_result" for b in m["content"])
        )
        cohort, arm = _arm_of(body)
        script = self.scripts.get((cohort, arm)) or self.scripts.get(("", arm)) or _default_script
        blocks = script(body, turn)
        reply: dict[str, Any] = {
            "content": blocks,
            "stop_reason": "tool_use"
            if any(b["type"] == "tool_use" for b in blocks)
            else "end_turn",
            "usage": usage,
        }
        if any("caller" in b for b in blocks):
            reply["container"] = {"id": "cnt-1"}
        return httpx.Response(200, json=reply)

    def _mcp(self, request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        if method == "initialize":
            result: dict[str, Any] = {"instructions": LISTING["instructions"]}
        elif method == "tools/list":
            result = {"tools": LISTING["tools"]}
        else:
            self.mcp_calls.append(message["params"])
            result = {"content": [], "structuredContent": self.loom_result}
        answer = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        return httpx.Response(200, json=answer, headers={"mcp-session-id": "sid-1"})


class _Result:
    def __init__(self, rows: list[list[Any]] | None = None, named: list[dict] | None = None):
        self.result_rows = rows or []
        self._named = named or []

    def named_results(self) -> list[dict[str, Any]]:
        return self._named


class Ledger:
    """The bench server's ClickHouse: one request row per call the MCP endpoint received
    with the run's ids, which `edit` may change before the read returns them."""

    def __init__(self, world: World, *, columns: int = 2) -> None:
        self.world = world
        self.columns = columns
        self.reads: list[dict[str, Any]] = []
        self.edit: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] = lambda rows: rows
        self.closed = False

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        if sql == rs.LEDGER_COLUMNS_SQL:
            assert parameters == {"db": physical(SCHEMA)}
            return _Result(rows=[[self.columns]])
        assert sql == qualify(rs.LEDGER_SQL) and parameters is not None
        self.reads.append(parameters)
        rows = []
        for n, params in enumerate(self.world.mcp_calls):
            meta = params.get("_meta", {}).get("loom", {})
            if not str(meta.get("prompt_id", "")).startswith(parameters["run_prefix"]):
                continue
            args = params["arguments"]
            namespace = args.get("namespace") or (args.get("arguments") or {}).get("namespace")
            rows.append(
                {
                    "ts_text": f"2026-12-18 10:00:{n:02d}.000",
                    "request_id": f"req-{n}",
                    "prompt_id": meta["prompt_id"],
                    "tool_call_id": meta["tool_call_id"],
                    "operation": "search.query",
                    "namespace": namespace or CORPUS,
                    "success": 1,
                    "error_code": "",
                    "upstream_cost_usd": 0.001,
                    "args": {"top_k": "8"},
                }
            )
        return _Result(named=self.edit(rows)[: parameters["cap"]])

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------- running it


def _plan(tmp_path: Path, *extra: str, edit: Callable[[Path], None] | None = None) -> Path:
    """A plan of the single-fact items, one trial each, nothing held out, on a copy of the
    fixture inputs that `edit` may change first."""
    inputs = Path(shutil.copytree(FIXTURES, tmp_path / "inputs"))
    if edit is not None:
        edit(inputs)
    argv = [
        "plan",
        "--items",
        str(inputs / "items.jsonl"),
        "--cohorts",
        str(inputs / "cohorts.json"),
        "--model",
        MODEL,
        "--judge-model",
        MODEL,
        "--margin-pp",
        "7",
        "--budget",
        "400",
        "--strata",
        "single_fact",
        "--trials",
        "1",
        "--hold-out",
        "0",
        "--out",
        str(inputs / "plan.json"),
        *extra,
    ]
    assert rs.main(argv) == 0
    return inputs


def _args(inputs: Path, out: Path, *extra: str) -> argparse.Namespace:
    return rs.parser().parse_args(
        [
            "run",
            "--plan",
            str(inputs / "plan.json"),
            "--items",
            str(inputs / "items.jsonl"),
            "--cohorts",
            str(inputs / "cohorts.json"),
            "--base-url",
            BASE_URL,
            "--out",
            str(out),
            *extra,
        ]
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_API_KEY", jwt({"sub": "read-surface", "org": "acme"}))


class _Clock:
    """A monotonic clock that only the run's sleeps move."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _run(
    inputs: Path, out: Path, world: World, ledger: Ledger, *extra: str, connect: Any = None
) -> int:
    clock = _Clock()
    return asyncio.run(
        rs.run_replay(
            _args(inputs, out, *extra),
            transport=httpx.MockTransport(world.handle),
            connect=connect or (lambda: ledger),
            sleep=clock.sleep,
            clock=clock,
        )
    )


@dataclasses.dataclass
class Done:
    code: int
    out: Path
    inputs: Path
    world: World
    ledger: Ledger
    stdout: str
    stderr: str

    def trials(self) -> list[TrialRecord]:
        return read_jsonl(self.out / RUN_FILES["trials"], TrialRecord)

    def rows(self) -> list[Row]:
        return read_jsonl(self.out / RUN_FILES["rows"], Row)

    def proofs(self) -> dict[tuple[str, str], Proof]:
        return load_proofs(self.out / RUN_FILES["proofs"])

    def trial(self, cohort: str, arm: str) -> TrialRecord:
        return next(t for t in self.trials() if (t.cohort, t.arm) == (cohort, arm))


@pytest.fixture
def paid(tmp_path: Path, env: None, capsys: pytest.CaptureFixture[str]) -> Callable[..., Done]:
    """Runs a paid replay of the single-fact plan in `world`."""

    def go(world: World | None = None, ledger: Ledger | None = None) -> Done:
        world = world or World()
        ledger = ledger or Ledger(world)
        inputs = _plan(tmp_path)
        capsys.readouterr()
        out = tmp_path / "run"
        code = _run(inputs, out, world, ledger, "--paid")
        captured = capsys.readouterr()
        return Done(code, out, inputs, world, ledger, captured.out, captured.err)

    return go


# ---------------------------------------------------------------- refusals and the dry run


def test_a_run_without_paid_checks_estimates_and_spends_nothing(
    tmp_path: Path, env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _plan(tmp_path)
    capsys.readouterr()
    world = World()
    out = tmp_path / "run"
    ledger = Ledger(world)
    assert _run(inputs, out, world, ledger) == 0
    plan = json.loads((inputs / "plan.json").read_text())
    low, high = plan["estimate_usd"]
    assert capsys.readouterr().out.splitlines() == [
        f"run: plan {plan_sha256(plan)[:12]} checked; estimate ${low:,.2f} to ${high:,.2f}",
        "run: trials per arm: a0 2, a5 2, b 2",
        "run: dry; add --paid to spend up to $400.00 (the owner's approval)",
    ]
    assert world.agent_bodies == world.judge_bodies == world.mcp_calls == []
    assert not out.exists() and ledger.closed


def test_a_plan_this_checkout_no_longer_matches_refuses_before_any_request(
    tmp_path: Path, env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _plan(tmp_path)
    capsys.readouterr()
    monkeypatch.setattr(rs, "SYSTEM_PROMPT", rs.SYSTEM_PROMPT + " Be brief.")
    world = World()

    def connect() -> Any:
        raise AssertionError("the ledger is not read for a refused plan")

    assert _run(inputs, tmp_path / "run", world, Ledger(world), "--paid", connect=connect) == 2
    assert "plan: system_prompt_sha256 at this checkout differs" in capsys.readouterr().err
    assert world.agent_bodies == world.judge_bodies == world.mcp_calls == []


def _no_clickhouse() -> Any:
    raise ConnectionRefusedError("connection refused")


@pytest.mark.parametrize(
    ("columns", "connect", "line"),
    [
        (
            1,
            None,
            "run: the bench server's ledger has no prompt_id and tool_call_id columns; run "
            "against a build that records them",
        ),
        (
            2,
            _no_clickhouse,
            "run: ledger proofs read the bench server's ClickHouse; set LOOM_CH_* to it: "
            "ConnectionRefusedError: connection refused",
        ),
    ],
)
def test_a_ledger_that_cannot_prove_calls_refuses_the_run(
    tmp_path: Path,
    env: None,
    capsys: pytest.CaptureFixture[str],
    columns: int,
    connect: Any,
    line: str,
) -> None:
    inputs = _plan(tmp_path)
    world = World()
    ledger = Ledger(world, columns=columns)
    code = _run(inputs, tmp_path / "run", world, ledger, "--paid", connect=connect)
    assert code == 2 and capsys.readouterr().err.splitlines() == [line]
    assert world.agent_bodies == [] and ledger.closed == (connect is None)


@pytest.mark.parametrize("left", ["spend", "transcripts", "trials"])
def test_a_folder_a_run_left_finished_or_stopped_partway_is_refused(
    tmp_path: Path, env: None, capsys: pytest.CaptureFixture[str], left: str
) -> None:
    inputs = _plan(tmp_path)
    capsys.readouterr()
    out = tmp_path / "run"
    (out / RUN_FILES["transcripts"]).mkdir(parents=True)
    if left != "transcripts":
        (out / RUN_FILES[left]).write_text("{}\n")
    world = World()
    assert _run(inputs, out, world, Ledger(world), "--paid") == 2
    assert capsys.readouterr().err.splitlines() == [
        f"run: {out} holds a run already; pick another --out"
    ]
    assert world.agent_bodies == [] and not (out / RUN_FILES["plan"]).exists()


def test_a_token_without_an_org_refuses(
    tmp_path: Path, env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _plan(tmp_path)
    capsys.readouterr()
    world = World()
    monkeypatch.setenv("LOOM_API_KEY", jwt({"sub": "read-surface"}))
    assert _run(inputs, tmp_path / "run", world, Ledger(world)) == 2
    assert capsys.readouterr().err.splitlines() == [
        "run: the token in $LOOM_API_KEY names no org; mint one with loom mint-token"
    ]


def test_recordings_that_answer_one_request_twice_refuse(
    tmp_path: Path, env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    # The plan pins the recordings file as it is, so the conflict is in it from the start.
    def conflict(inputs: Path) -> None:
        path = inputs / "recordings.jsonl"
        first = json.loads(path.read_text().splitlines()[0])
        with path.open("a") as f:
            f.write(json.dumps({**first, "text": "[]"}) + "\n")

    inputs = _plan(tmp_path, edit=conflict)
    capsys.readouterr()
    world = World()
    assert _run(inputs, tmp_path / "run", world, Ledger(world), "--paid") == 2
    assert capsys.readouterr().err.splitlines() == [
        "recordings: recordings.jsonl: lines 1 and 8: tool tickets_search answers one request "
        "with two results; one snapshot answers each request once"
    ]
    assert world.agent_bodies == []


# ---------------------------------------------------------------- a paid run


def test_a_paid_run_proves_every_arm_then_labels_and_writes_the_run_folder(
    paid: Callable[..., Done],
) -> None:
    done = paid()
    assert done.code == 0, done.stderr
    assert sorted(p.name for p in done.out.iterdir()) == sorted(RUN_FILES.values())
    trials = done.trials()
    assert [(t.cohort, t.arm) for t in trials] == [
        ("coding_agent", "a0"),
        ("coding_agent", "a5"),
        ("coding_agent", "b"),
        ("framework_agent", "a0"),
        ("framework_agent", "a5"),
        ("framework_agent", "b"),
    ]
    assert not any(t.broken for t in trials)
    proofs = done.proofs()
    assert all(p.proved for p in proofs.values()), [p.failures for p in proofs.values()]
    assert proofs[("coding_agent", "a5")].programmatic_trials == 1
    assert proofs[("coding_agent", "b")].calls == 1
    # Every proof line prints before the run's last line, and a proved arm's figures follow.
    lines = done.stdout.splitlines()
    assert lines[0] == "proof framework_agent/a0: passed (1 trials, broken 0)"
    assert lines[1].startswith("  framework_agent/a0: 1 tool calls, 0 tool searches, ")
    assert lines[-1].startswith(f"run: {done.out} written; spent $")

    # Each Loom call declares the trial's prompt id and its own tool_use id.
    run_id = trials[0].prompt_id.split(":")[0]
    assert sorted(c["_meta"]["loom"]["prompt_id"] for c in done.world.mcp_calls) == [
        f"{run_id}:rs-c01:b:1",
        f"{run_id}:rs-f01:b:1",
    ]
    meta = done.world.mcp_calls[0]["_meta"]["loom"]
    assert meta["tool_call_id"] == "toolu_b_1" and meta["benchmark_variant"] == "b"
    read = done.ledger.reads[-1]
    assert (read["org"], read["run_prefix"]) == ("acme", f"{run_id}:") and done.ledger.closed
    ledger = read_jsonl(done.out / RUN_FILES["ledger"], LedgerRow)
    assert [r.tool_call_id for r in ledger] == ["toolu_b_1", "toolu_b_1"]
    assert ledger[0].ts == "2026-12-18T10:00:00.000Z"

    # The proofs come again from the files alone.
    plan = load_plan(done.out / RUN_FILES["plan"])
    by_prompt: dict[str, list[LedgerRow]] = {}
    for row in ledger:
        by_prompt.setdefault(row.prompt_id, []).append(row)
    for (cohort, arm), proof in proofs.items():
        mine = [t for t in trials if (t.cohort, t.arm) == (cohort, arm)]
        assert rs.prove_arm(plan.cohort(cohort), arm, mine, by_prompt) == proof


def test_a_paid_run_labels_its_answers_and_writes_rows_and_calibration(
    paid: Callable[..., Done],
) -> None:
    done = paid()
    rows = {(r.cohort, r.arm): r for r in done.rows()}
    assert all(r.label == "CORRECT" for r in rows.values())
    # Six trials are graded, then the calibration's two known-correct answers.
    assert len(done.world.judge_bodies) == 8
    a0, b = rows[("framework_agent", "a0")], rows[("framework_agent", "b")]
    assert (a0.tool_calls, a0.tool_turns, a0.upstream_calls, a0.model_calls) == (1, 1, 1, 2)
    assert (b.upstream_calls, b.loom_cost_usd) == (0, pytest.approx(0.001))
    assert a0.first_evidence_basis == "gold" and a0.first_evidence_ms is not None
    assert (a0.gold_in_reach, a0.selection_error) == (True, False)
    assert (b.gold_in_reach, b.selection_error) == (True, False)
    assert a0.tokens_uncached == 2000 and a0.tokens_basis == "measured"
    assert set(a0.tokens_by_part) == set(COMPONENTS)
    assert a0.definitions_basis == "estimated" and a0.listing_sha256 == ""
    assert b.listing_sha256 == done.trial("framework_agent", "b").listing_sha256 != ""
    assert (done.out / RUN_FILES["aa_rows"]).read_text() == ""

    calibration = json.loads((done.out / RUN_FILES["calibration"]).read_text())
    probes = [
        {
            "question": "Who owns the billing export job?",
            "gold": ANSWER,
            "category": "single_fact",
            "truth": "CORRECT",
            "generated": ANSWER,
            "label": "CORRECT",
        }
    ] * 2
    assert calibration == summarize(probes, MODEL)
    parsed = parse_calibration(str(done.out / RUN_FILES["calibration"]))
    assert parsed is not None and (parsed.tpr, parsed.n_pos) == (1.0, 2)

    journal = [
        json.loads(line) for line in (done.out / RUN_FILES["spend"]).read_text().splitlines()
    ]
    keys = {line["key"] for line in journal if line["op"] == "reserve"}
    assert {k.split(":")[0] for k in keys} == {"judge", "calibration", trials_run_id(done)}
    assert all(line["op"] in ("reserve", "settle") for line in journal)


def trials_run_id(done: Done) -> str:
    return done.trials()[0].prompt_id.split(":")[0]


def test_a_recording_miss_makes_a_broken_run_and_leaves_the_proof_standing(
    paid: Callable[..., Done],
) -> None:
    world = World()

    def unrecorded(body: dict[str, Any], turn: int) -> list[dict[str, Any]]:
        if turn:
            return [{"type": "text", "text": ANSWER}]
        return [_use("toolu_a0_1", "wiki_search", query="who owns billing")]

    world.script("", "a0", unrecorded)
    done = paid(world)
    assert done.code == 0, done.stderr
    a0 = done.trial("coding_agent", "a0")
    assert a0.broken == "recording_miss: wiki_search" and a0.calls[0].recording_miss
    proof = done.proofs()[("coding_agent", "a0")]
    assert proof.proved and proof.broken == {"rs-c01": "recording_miss: wiki_search"}
    assert "proof coding_agent/a0: passed (1 trials, broken 1)" in done.stdout
    # A broken trial reaches no judge: four graded, two calibration probes.
    assert len(done.world.judge_bodies) == 6
    row = next(r for r in done.rows() if (r.cohort, r.arm) == ("coding_agent", "a0"))
    assert (row.status, row.label, row.upstream_calls) == ("broken", "", 0)


def test_arm_b_calling_a_per_system_read_tool_fails_and_prints_no_number(
    paid: Callable[..., Done],
) -> None:
    world = World()

    def reads_tickets(body: dict[str, Any], turn: int) -> list[dict[str, Any]]:
        if turn:
            return [{"type": "text", "text": ANSWER}]
        return [_use("toolu_b_1", "tickets_search", query="search API latency")]

    world.script("framework_agent", "b", reads_tickets)
    done = paid(world)
    assert done.code == 1
    proof = done.proofs()[("framework_agent", "b")]
    prompt_id = done.trial("framework_agent", "b").prompt_id
    assert proof.failures == (
        f"{prompt_id}/toolu_b_1: the per-system read tool tickets_search called in b",
    )
    assert (
        f"proof framework_agent/b: FAILED, no number for this arm: {proof.failures[0]}"
        in done.stdout.splitlines()
    )
    assert not any(line.startswith("  framework_agent/b:") for line in done.stdout.splitlines())
    assert any(line.startswith("  framework_agent/a0:") for line in done.stdout.splitlines())
    # The failed arm's answers reach no judge.
    rows = {(r.cohort, r.arm): r for r in done.rows()}
    assert rows[("framework_agent", "b")].label == "" and len(done.world.judge_bodies) == 7


def test_residual_writes_lookups_and_refused_loom_writes_are_counted_apart(
    paid: Callable[..., Done],
) -> None:
    world = World()

    def residual(body: dict[str, Any], turn: int) -> list[dict[str, Any]]:
        if turn == 0:
            select = "select:tickets_comment,tickets_find_user,loom_op"
            return [_use("toolu_s", rs.TOOL_SEARCH, query=select)]
        if turn == 1:
            return [
                _use(
                    "toolu_w",
                    "tickets_comment",
                    key="OPS-112",
                    body="Linked the latency dashboard.",
                ),
                _use("toolu_l", "tickets_find_user", email="owner@example.com"),
                _use("toolu_m", "loom_op", op="memory.set", arguments={"key": "k", "value": "v"}),
                _use("toolu_q", "loom_search", query="billing export owner"),
            ]
        return [{"type": "text", "text": ANSWER}]

    world.script("framework_agent", "b", residual)
    done = paid(world)
    assert done.code == 0, done.stderr
    proof = done.proofs()[("framework_agent", "b")]
    assert proof.proved, proof.failures
    assert proof.counted_apart == {
        "residual_write": 1,
        "residual_lookup": 1,
        "writes_refused": 1,
        "tool_search_calls": 1,
    }
    assert proof.calls == 1  # only the search reached the server
    assert [c["name"] for c in done.world.mcp_calls].count("loom_op") == 0


# ---------------------------------------------------------------- proofs on records


@pytest.fixture
def records(paid: Callable[..., Done]) -> Done:
    done = paid()
    assert done.code == 0, done.stderr
    return done


def _ledger_of(done: Done) -> dict[str, list[LedgerRow]]:
    by_prompt: dict[str, list[LedgerRow]] = {}
    for row in read_jsonl(done.out / RUN_FILES["ledger"], LedgerRow):
        by_prompt.setdefault(row.prompt_id, []).append(row)
    return by_prompt


def _prove(done: Done, t: TrialRecord, rows: Any = None, **kw: Any) -> Proof:
    plan = load_plan(done.out / RUN_FILES["plan"])
    return rs.prove_arm(
        plan.cohort(t.cohort), t.arm, [t], _ledger_of(done) if rows is None else rows, **kw
    )


def _row(t: TrialRecord, **changes: Any) -> LedgerRow:
    base = LedgerRow(
        ts="2026-12-18T10:00:00.000Z",
        request_id="req-x",
        prompt_id=t.prompt_id,
        tool_call_id=t.calls[0].tool_call_id,
        operation="search.query",
        namespace=CORPUS,
        success=True,
        error_code="",
        upstream_cost_usd=0.0,
        args={},
    )
    return dataclasses.replace(base, **changes)


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        (lambda t: [], "/toolu_b_1: no ledger row"),
        (lambda t: [_row(t), _row(t, request_id="req-y")], "/toolu_b_1: 2 ledger rows"),
        (
            lambda t: [_row(t, namespace="other")],
            f"/toolu_b_1: its ledger row is in namespace other, not the corpus namespace {CORPUS}",
        ),
        (
            lambda t: [_row(t), _row(t, tool_call_id="toolu_9")],
            "/toolu_9: a Loom call the transcript does not hold",
        ),
    ],
)
def test_arm_b_proof_joins_each_loom_call_to_one_ledger_row(
    records: Done, rows: Callable[[TrialRecord], list[LedgerRow]], reason: str
) -> None:
    t = records.trial("framework_agent", "b")
    proof = _prove(records, t, {t.prompt_id: rows(t)})
    assert not proof.proved and proof.failures == (t.prompt_id + reason,)


def test_a_ledger_read_at_its_cap_fails_and_an_a0_ledger_row_fails(records: Done) -> None:
    t = records.trial("framework_agent", "b")
    assert _prove(records, t, capped=True).failures == ("more ledger rows than calls",)
    a0 = records.trial("framework_agent", "a0")
    proof = _prove(records, a0, {a0.prompt_id: [_row(a0)]})
    assert proof.failures == (f"{a0.prompt_id}: 1 ledger rows carry this trial's prompt id",)


def test_a5_offering_more_than_its_main_tools_fails(records: Done) -> None:
    t = records.trial("framework_agent", "a5")
    extra = ("tickets_get", "wiki_page", "metrics_query", "tickets_comment")
    heads = tuple(dataclasses.replace(h, offered=h.offered + extra) for h in t.heads)
    proof = _prove(records, dataclasses.replace(t, heads=heads))
    assert not proof.proved
    assert proof.failures[0].startswith(f"{t.prompt_id}: the first request offers ")
    assert proof.failures[1] == (
        f"{t.prompt_id}: requests offer metrics_query, tickets_comment, tickets_get, wiki_page, "
        "which no tool search loaded"
    )


def _call(t: TrialRecord, tool: str, turn: int, **changes: Any) -> CallTrace:
    return dataclasses.replace(
        t.calls[0], tool=tool, tool_call_id=f"toolu_{tool}", turn=turn, **changes
    )


def test_a_deferred_tool_counts_only_after_a_tool_search_loaded_it(records: Done) -> None:
    t = records.trial("framework_agent", "a5")
    early = dataclasses.replace(t, calls=(*t.calls, _call(t, "tickets_get", 0)))
    assert _prove(records, early).failures == (
        f"{t.prompt_id}/toolu_tickets_get: tickets_get called before a tool search loaded it",
    )
    search = _call(t, rs.TOOL_SEARCH, 0, loaded=("tickets_get",))
    loaded = dataclasses.replace(t, calls=(search, _call(t, "tickets_get", 1)))
    heads = (
        *t.heads,
        dataclasses.replace(t.heads[-1], offered=(*t.heads[-1].offered, "tickets_get")),
    )
    assert _prove(records, dataclasses.replace(loaded, heads=heads)).proved


@pytest.mark.parametrize("arm", ["a5", "b"])
def test_a_request_without_the_planned_instruction_fails(records: Done, arm: str) -> None:
    t = records.trial("framework_agent", arm)
    heads = tuple(dataclasses.replace(h, system_sha256="0" * 64) for h in t.heads)
    assert _prove(records, dataclasses.replace(t, heads=heads)).failures == (
        f"{t.prompt_id}: a request's system prompt is not the arm's planned one",
    )


@pytest.mark.parametrize("arm", ["a5", "b"])
def test_a_reduce_path_needs_a_programmatic_call_where_the_plan_records_one(
    records: Done, arm: str
) -> None:
    coding = records.trial("coding_agent", arm)
    assert _prove(records, coding).programmatic_trials == 1
    direct = tuple(dataclasses.replace(c, caller="direct") for c in coding.calls)
    assert _prove(records, dataclasses.replace(coding, calls=direct)).failures == (
        "reduce path recorded but no programmatic call ran",
    )
    # The framework cohort's reduce path is omitted: direct calls prove its arm.
    framework = records.trial("framework_agent", arm)
    assert all(c.caller == "direct" for c in framework.calls)
    assert _prove(records, framework).proved


def test_arm_b_with_other_tools_than_planned_fails(records: Done) -> None:
    t = records.trial("framework_agent", "b")
    proof = _prove(records, dataclasses.replace(t, tools_sha256="f" * 64))
    planned = load_plan(records.out / RUN_FILES["plan"]).cohort("framework_agent").b_tools_sha256
    assert proof.failures == (
        f"{t.prompt_id}: its tool definitions hash ffffffffffff, not the plan's {planned[:12]}",
    )


def test_no_trial_fails_the_arm(records: Done) -> None:
    plan = load_plan(records.out / RUN_FILES["plan"])
    proof = rs.prove_arm(plan.cohort("coding_agent"), "a0", [], {})
    assert proof.failures == ("no trial ran",) and rs.proof_lines(proof, []) == [
        "proof coding_agent/a0: FAILED, no number for this arm: no trial ran"
    ]


# ---------------------------------------------------------------- spend, ledger wait, judge


def test_the_spend_cap_withholds_trials_and_exits_3(
    paid: Callable[..., Done], monkeypatch: pytest.MonkeyPatch
) -> None:
    def small(cap_usd: float, journal: Any = None) -> SpendLedger:
        return SpendLedger(2.0, journal=journal)

    monkeypatch.setattr(rs, "SpendLedger", small)
    done = paid()
    assert done.code == 3
    withheld = [line for line in done.stderr.splitlines() if line.startswith("withheld: ")]
    assert len(withheld) == 1 and withheld[0].startswith("withheld: spend_cap (")
    assert "the spend cap withheld" in done.stderr
    journal = (done.out / RUN_FILES["spend"]).read_text().splitlines()
    assert journal and all(json.loads(line)["op"] in ("reserve", "settle") for line in journal)
    assert len(done.trials()) < 6


def test_await_ledger_polls_until_the_rows_land_or_the_wait_ends() -> None:
    clock = _Clock()
    landed: list[list[str]] = [[], ["r1"], ["r1", "r2"]]

    def read() -> list[str]:
        return landed.pop(0) if len(landed) > 1 else landed[0]

    rows = asyncio.run(rs.await_ledger(read, 2, sleep=clock.sleep, clock=clock))  # type: ignore[arg-type]
    assert rows == ["r1", "r2"] and clock.slept == [rs.LEDGER_POLL_S] * 2
    clock = _Clock()
    rows = asyncio.run(rs.await_ledger(lambda: [], 1, sleep=clock.sleep, clock=clock))
    assert rows == [] and sum(clock.slept) == rs.LEDGER_SETTLE_S


def test_a_ledger_row_that_never_lands_fails_its_call_after_the_wait(
    paid: Callable[..., Done],
) -> None:
    world = World()
    ledger = Ledger(world)
    ledger.edit = lambda rows: [r for r in rows if not r["prompt_id"].endswith(":rs-f01:b:1")]
    done = paid(world, ledger)
    assert done.code == 1
    prompt_id = done.trial("framework_agent", "b").prompt_id
    assert done.proofs()[("framework_agent", "b")].failures == (
        f"{prompt_id}/toolu_b_1: no ledger row",
    )
    assert len(ledger.reads) == rs.LEDGER_SETTLE_S / rs.LEDGER_POLL_S + 1


def test_ledger_rows_read_the_runs_prompt_ids_with_bound_parameters() -> None:
    world = World()
    world.mcp_calls.append(
        {
            "name": "loom_search",
            "arguments": {"query": "q", "namespace": CORPUS},
            "_meta": {"loom": {"prompt_id": "rs-1:c:b:1", "tool_call_id": "toolu_1"}},
        }
    )
    ledger = Ledger(world)
    since = datetime(2026, 12, 18, 9, 59, tzinfo=UTC)
    rows = rs.ledger_rows(ledger, org="acme", since=since, run_id="rs-1", cap=5)
    assert ledger.reads == [
        {
            "org": "acme",
            "since": "2026-12-18 09:59:00.000",
            "run_prefix": "rs-1:",
            "cap": 5,
        }
    ]
    assert rows == [
        LedgerRow(
            ts="2026-12-18T10:00:00.000Z",
            request_id="req-0",
            prompt_id="rs-1:c:b:1",
            tool_call_id="toolu_1",
            operation="search.query",
            namespace=CORPUS,
            success=True,
            error_code="",
            upstream_cost_usd=0.001,
            args={"top_k": "8"},
        )
    ]
    assert "{run_prefix:String}" in rs.LEDGER_SQL and "LIMIT {cap:UInt32}" in rs.LEDGER_SQL


def test_a_judge_failure_marks_the_trial_broken(paid: Callable[..., Done]) -> None:
    world = World()
    world.judge_status = 400
    done = paid(world)
    assert done.code == 0, done.stderr
    assert {t.broken for t in done.trials()} == {"judge_failure"}
    proof = done.proofs()[("coding_agent", "a0")]
    assert proof.proved and proof.broken == {"rs-c01": "judge_failure"}
    assert {r.status for r in done.rows()} == {"broken"}


# ---------------------------------------------------------------- figures


def _trace(turn: int, latency_ms: int, caller: str = "direct") -> CallTrace:
    return CallTrace(
        prompt_id="p",
        tool_call_id=f"t{turn}-{latency_ms}",
        tool="wiki_search",
        op="",
        caller=caller,
        turn=turn,
        ended_ms=latency_ms,
        latency_ms=latency_ms,
        is_error=False,
        forwarded=False,
    )


def test_tool_figures_count_turns_and_the_slowest_call_of_each() -> None:
    calls = [_trace(0, 300), _trace(0, 500), _trace(1, 200), _trace(1, 900, caller="runner")]
    assert rs.tool_figures(calls) == (3, 2, 700)


def test_first_evidence_is_the_first_result_holding_a_gold_source() -> None:
    gold = {"evidence": [{"source_uri": GOLD_URI}]}
    calls = [_trace(0, 300), _trace(1, 800)]
    assert rs.first_evidence(calls, ["nothing", f"see {GOLD_URI}"], gold) == (800, "gold")
    assert rs.first_evidence(calls, ["a", "b"], gold) == (None, "gold")
    assert rs.first_evidence(calls, ["a", "b"], None) == (300, "proxy")


@pytest.mark.parametrize(
    ("sources", "selection_error"), [(["tickets"], True), (["wiki"], False), (None, False)]
)
def test_a_loom_search_whose_sources_miss_the_evidence_is_a_selection_error(
    records: Done, sources: Sequence[str] | None, selection_error: bool
) -> None:
    record = records.trial("framework_agent", "b")
    items = {it.id: it for it in rs.load_items(records.inputs / "items.jsonl")}
    args: dict[str, Any] = {"query": "billing export owner"}
    if sources is not None:
        args["sources"] = list(sources)
    call = ToolCall(
        tool="loom_search",
        op="search.query",
        args_sha256="",
        result_chars=0,
        truncated=False,
        latency_ms=1,
        is_error=False,
        text="",
        args=args,
    )
    result = LoopResult(
        answer=ANSWER,
        requests=[],
        calls=[call],
        turns=2,
        limit_hit=False,
        tool_search_calls=0,
        messages=[],
    )
    setup = rs.arm_setup(rs.load_cohorts(records.inputs / "cohorts.json")["framework_agent"], "b")
    trial = rs.Trial(items["rs-f01"], record, result, setup)
    cohort = load_plan(records.out / RUN_FILES["plan"]).cohort("framework_agent")
    assert rs.in_reach(trial, cohort) == (True, selection_error)


def test_a_rows_definitions_basis_comes_from_its_own_counts(records: Done) -> None:
    cohort = rs.load_cohorts(records.inputs / "cohorts.json")["framework_agent"]
    item = next(it for it in rs.load_items(records.inputs / "items.jsonl") if it.id == "rs-f01")
    plan_cohort = load_plan(records.out / RUN_FILES["plan"]).cohort("framework_agent")
    spec = CohortFile(
        version=1,
        cohorts=(),
        tool_classes=rs.tool_classes(plan_cohort),
        input_includes_cache="false",
    )

    def trial(arm: str) -> rs.Trial:
        setup = rs.arm_setup(cohort, arm)
        offered = tuple(str(t["name"]) for t in setup.tools)
        head = RequestHead(sha256_text(setup.system), offered, "", False, 1)
        result = LoopResult(
            answer=ANSWER,
            requests=[RequestUsage(100, 0, 0, 0, 10)],
            calls=[],
            turns=1,
            limit_hit=False,
            tool_search_calls=0,
            messages=[{"role": "user", "content": [{"type": "text", "text": item.question}]}],
            heads=[head],
        )
        return rs.Trial(item, records.trial("framework_agent", arm), result, setup)

    a0, a5 = trial("a0"), trial("a5")
    a0_definitions = canonical_json([a0.setup.definitions[n] for n in a0.result.heads[0].offered])

    def count(request: httpx.Request) -> httpx.Response:
        asked = json.loads(request.content)
        if asked["content"] == a0_definitions:
            return httpx.Response(500)
        return httpx.Response(200, json={"tokens": 40})

    with httpx.Client(transport=httpx.MockTransport(count)) as client:
        counts = DefinitionCounts("http://count.test", client)
        # A failed count leaves its own row estimated, not the rows counted after it.
        assert [rs.token_parts(t, MODEL, counts, spec)[1] for t in (a0, a5)] == [False, True]
    assert rs.token_parts(a5, MODEL, DefinitionCounts(), spec)[1] is False


# ---------------------------------------------------------------- the records


def test_records_round_trip_and_a_missing_key_names_file_line_and_key(
    records: Done, tmp_path: Path
) -> None:
    trials = records.trials()
    path = tmp_path / "again.jsonl"
    write_jsonl(path, trials)
    assert read_jsonl(path, TrialRecord) == trials
    assert isinstance(trials[0].heads[0], RequestHead)
    lines = path.read_text().splitlines()
    first = json.loads(lines[0])
    del first["arm"]
    path.write_text(json.dumps(first) + "\n")
    with pytest.raises(ValueError) as e:
        read_jsonl(path, TrialRecord)
    assert str(e.value) == "again.jsonl: line 1: no arm"
    plan = json.loads((records.out / RUN_FILES["plan"]).read_text())
    del plan["cohorts"]["coding_agent"]["units"]
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    with pytest.raises(ValueError) as e:
        load_plan(tmp_path / "plan.json")
    assert str(e.value) == "plan.json: no cohorts.coding_agent.units"


def test_calibration_probes_pair_each_gold_with_a_wrong_answer_of_its_stratum() -> None:
    def item(n: int, stratum: str, answer: str) -> rs.Item:
        return dataclasses.replace(
            rs.load_items(FIXTURES / "items.jsonl")[0],
            id=f"rs-x{n}",
            stratum=stratum,
            gold={"answer": answer},
        )

    items = [
        item(1, "single_fact", "The data platform team owns it."),
        item(2, "single_fact", "Ticket OPS-112 tracks it."),
        item(3, "precedent", "Renewed by hand."),
    ]
    probes = rs.calibration_probes(items, seed=0)
    truths = sorted((p["gold"], p["truth"], p["generated"]) for p in probes)
    assert truths == [
        ("Renewed by hand.", "CORRECT", "Renewed by hand."),
        ("The data platform team owns it.", "CORRECT", "The data platform team owns it."),
        ("The data platform team owns it.", "WRONG", "Ticket OPS-112 tracks it."),
        ("Ticket OPS-112 tracks it.", "CORRECT", "Ticket OPS-112 tracks it."),
        ("Ticket OPS-112 tracks it.", "WRONG", "The data platform team owns it."),
    ]
