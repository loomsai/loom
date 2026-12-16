"""bench/raw_sessions.py: the pre-registered agent stage, from its plan to its report.

The Loom server and the Anthropic API are one fake (`raw_sessions_fakes.FakeWorld`) that
logs every request in order, so a test reads what was sent, to which namespace and when.
The report's layout is pinned by `fixtures/raw_sessions_report_golden.json`; regenerate it
with `python -m tests.unit.test_bench_raw_sessions --capture` only when a printed line
changes on purpose.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import csv
import dataclasses
import hashlib
import json
import math
import re
import shlex
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from bench import bench_namespaces, raw_sessions
from bench._gate import DEFAULT_FAILURE_LIMIT, paired_score_gate
from bench.agent_arms import (
    SHIPPED_SYSTEM_PROMPT,
    HookOutput,
    claude_code,
    hook_variables,
    plugin_descriptors,
)
from bench.agent_loop import CALIBRATION_KEY, TOOL_SEARCH, LoopLimits, SpendLedger, spend_cap
from bench.raw_sessions import (
    MINT_HINT,
    DatasetItem,
    ItemState,
    Progress,
    Question,
    Thread,
    Turn,
    agent_flag_refusals,
    dry_run,
    run_stage,
    stage_check,
    token_claims_refusals,
)
from server.llm import traits
from server.observability.cost_accumulator import turn_cost_usd
from tests.unit import raw_sessions_fakes
from tests.unit.raw_sessions_fakes import (
    CLAIMS,
    CONVERSATION_SEARCH,
    MCP_SESSION,
    MODEL,
    FakeAdapter,
    FakeWorld,
    jwt,
    make_item,
)

BASE = "http://loom.test"
GOLDEN = Path(__file__).resolve().parent / "fixtures" / "raw_sessions_report_golden.json"


class Killed(BaseException):
    """A kill mid-run: nothing in the stage catches it."""


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real env file, model snapshot, long polls or leftover namespaces."""
    traits.reset_for_tests()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(raw_sessions, "policy_lines", lambda model: [])
    monkeypatch.setattr(raw_sessions, "snapshot", lambda: {"llm": MODEL})
    monkeypatch.setattr(raw_sessions, "CHARGE_POLL_S", 0.001)
    monkeypatch.setattr(raw_sessions, "CHARGE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(raw_sessions, "GUARD_POLL_S", 0.001)
    monkeypatch.setattr(raw_sessions, "GUARD_TIMEOUT_S", 0.01)
    monkeypatch.setattr(bench_namespaces, "_MINTED", [])


def _args(tmp_path: Path, **over: Any) -> argparse.Namespace:
    args = argparse.Namespace(
        dry=False,
        plan_out="",
        plan="",
        resume="",
        out=str(tmp_path / "out"),
        out_given=True,
        base_url=BASE,
        token=jwt(CLAIMS),
        stage=None,
        org=None,
        model=None,
        agent_arms=None,
        repeats=None,
        gate_min_delta=None,
        aa=None,
        full_context=None,
        latency_tail=None,
        seed=42,
        concurrency=1,
        ingest_concurrency=2,
        import_concurrency=2,
        model_concurrency=4,
        keep_namespaces=False,
        transcripts=0,
        rejudge=True,
        gate_failure_limit=DEFAULT_FAILURE_LIMIT,
        heartbeat=0.0,
        blind_sample=10,
        max_spend_usd=None,
        spent_before=[],
    )
    for key, value in over.items():
        setattr(args, key, value)
    return args


def _plan(tmp_path: Path, adapter: FakeAdapter, items: list[DatasetItem], **over: Any) -> Path:
    """A dry run's plan: 3 arms, 1 repeat, no A/A, full context, one tail item."""
    flags = {
        "dry": True,
        "model": MODEL,
        "stage": "lme",
        "agent_arms": ["extracted", "raw_sessions", "both"],
        "repeats": 1,
        "aa": False,
        "full_context": True,
        "latency_tail": 1,
        "plan_out": str(tmp_path / "plans" / "lme.json"),
        **over,
    }
    args = _args(tmp_path, **flags)
    assert agent_flag_refusals(args, {}) == []
    assert dry_run(adapter, items, args, Path(args.out)) == 0
    return Path(args.plan_out)


def _paid(world: FakeWorld, adapter: FakeAdapter, items: list[DatasetItem], args: Any) -> int:
    by_id = {it.item_id: it for it in items}

    def load(ids: Any, org: str) -> dict[str, DatasetItem]:
        return {i: by_id[i] for i in ids if i in by_id}

    return asyncio.run(run_stage(adapter, args, load, transport=world.transport()))


def _stage(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    world: FakeWorld | None = None,
    *,
    plan: dict[str, Any] | None = None,
    **paid: Any,
) -> tuple[int, str, FakeWorld, Path]:
    """Plan two items, run them paid; (exit code, printed text, world, out)."""
    world = world or FakeWorld()
    adapter = FakeAdapter(world)
    items = [make_item("q1"), make_item("q2")]
    plan_path = _plan(tmp_path, adapter, items, **(plan or {}))
    capsys.readouterr()
    code = _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path), **paid))
    return code, capsys.readouterr().out, world, tmp_path / "out"


def _item_namespaces(world: FakeWorld) -> list[str]:
    return [
        b["namespace"] for b in world.ops("namespace.register") if "-probe-" not in b["namespace"]
    ]


def _positions(world: FakeWorld, op: str, ns: str) -> list[int]:
    """Positions in the log of `op` calls that name namespace `ns`."""
    out = []
    for n, (name, body) in enumerate(world.log):
        if name != op:
            continue
        names = [body.get("namespace")]
        if op == "erasure.request":
            names = [body["scope_value"]]  # one namespace per erasure
        if ns in names:
            out.append(n)
    return out


def _on_items(reply: Callable[[dict[str, Any]], httpx.Response | None]) -> Any:
    """An override for the item namespaces only: the probe keeps the default replies."""

    def override(body: dict[str, Any]) -> httpx.Response | None:
        return None if "-probe-" in body.get("namespace", "") else reply(body)

    return override


# ------------------------------------------------------------------ the mocked stage


def test_charge_then_erase_per_item(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, printed, world, out = _stage(tmp_path, capsys, FakeWorld(wrong_arms=("extracted",)))
    assert code == 0, printed
    rows = raw_sessions.read_jsonl(out / "rows.jsonl")
    done = raw_sessions.read_jsonl(out / "items.jsonl")
    fc = raw_sessions.read_jsonl(out / "full_context.jsonl")
    record = json.loads((out / "record.json").read_text())
    assert len(rows) == 6 and {r["arm"] for r in rows} == {"extracted", "raw_sessions", "both"}
    assert len(done) == 2 and all(i["construction"]["complete"] and i["erased"] for i in done)
    assert [r["question_id"] for r in fc] == record["plan"]["items"]
    a = record["analysis"]
    assert a["gate"]["verdict"] == "pass" and a["gate"]["calibration"]
    assert all(p["passed"] for p in a["proofs"].values())
    assert a["arms"]["extracted"]["build_tok"] > a["arms"]["raw_sessions"]["build_tok"] > 0
    # Each item is charged, then erased, before the next starts; full context runs last.
    first, second = _item_namespaces(world)
    assert (
        max(_positions(world, "cost.summary", first))
        < _positions(world, "erasure.request", first)[0]
    )
    assert (
        _positions(world, "erasure.request", first)[0]
        < _positions(world, "namespace.register", second)[0]
    )
    last_erase = _positions(world, "erasure.request", second)[0]
    fc_calls = [n for n, (op, _) in enumerate(world.log) if op == "full_context"]
    assert len(fc_calls) == 2 and min(fc_calls) > last_erase
    assert (out / "report.txt").read_text() in printed
    assert printed.index("item 2/2") < printed.index("LongMemEval-S (n=2")
    # The preflight erases the probe, once, before the judge calibration spends anything.
    probe = next(b["namespace"] for b in world.ops("namespace.register"))
    calibrate = next(n for n, (op, _) in enumerate(world.log) if op == "calibrate")
    assert len(_positions(world, "erasure.request", probe)) == 1
    assert _positions(world, "erasure.request", probe)[0] < calibrate
    assert world.erased == [probe, first, second]


class SlowServer(FakeWorld):
    """Answers an extraction after `extraction_s` seconds: a client whose read timeout is
    shorter gives up, while the server goes on and records the call."""

    def __init__(self, extraction_s: float) -> None:
        super().__init__()
        self.extraction_s = extraction_s
        self.read_timeouts: list[float] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        reply = super().handle(request)
        if request.url.path.endswith("/memory.set_from_messages"):
            read_timeout = request.extensions["timeout"]["read"]
            self.read_timeouts.append(read_timeout)
            if read_timeout < self.extraction_s:
                raise httpx.ReadTimeout("no answer in time", request=request)
        return reply


def test_slow_extraction_completes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = SlowServer(extraction_s=90.0)
    code, printed, _, out = _stage(tmp_path, capsys, world)
    assert code == 0, printed
    done = raw_sessions.read_jsonl(out / "items.jsonl")
    assert [(i["broken"], i["ingest"]["extraction_calls"]) for i in done] == [("", 2), ("", 2)]
    assert world.read_timeouts and min(world.read_timeouts) >= 300


def test_extraction_past_the_timeout_waits_for_its_charge(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The harness gives up on the call, but the server ran it: the item's charge waits
    # for its cost row instead of settling without it.
    world = SlowServer(extraction_s=raw_sessions.LOOM_CALL_TIMEOUT_S + 1)
    _, _, _, out = _stage(tmp_path, capsys, world)
    done = raw_sessions.read_jsonl(out / "items.jsonl")
    assert {i["broken"] for i in done} == {"extraction_failed"}
    assert [i["construction"]["sent"]["memory.set_from_messages"] for i in done] == [2, 2]
    assert all(i["construction"]["complete"] for i in done)


def test_failed_extraction_is_not_sent_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The server paid for the model before it answered 503: a second send pays again.
    world = FakeWorld()
    unavailable = {"detail": {"code": "BACKEND_UNAVAILABLE", "retryable": True}}
    world.overrides["memory.set_from_messages"] = _on_items(
        lambda body: httpx.Response(503, json=unavailable)
    )
    _, _, world, out = _stage(tmp_path, capsys, world)
    sent = Counter(b["session_id"] for b in world.ops("memory.set_from_messages"))
    assert len(sent) == 4 and set(sent.values()) == {1}
    done = raw_sessions.read_jsonl(out / "items.jsonl")
    assert {i["broken"] for i in done} == {"extraction_failed"}


def test_ingest_calls_in_flight_stay_under_the_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(raw_sessions, "server_pool_size", lambda: 4)
    world = FakeWorld(yields=True)  # each call takes time, so the items' calls overlap
    adapter = FakeAdapter(world)
    items = [make_item(f"q{i}") for i in range(4)]
    plan_path = _plan(tmp_path, adapter, items, latency_tail=0, full_context=False)
    bound = (
        "ingest bound: at most 2 extraction and import calls in flight across items; "
        "the server's ClickHouse pool holds 4 (LOOM_CH_POOL_MAXSIZE)"
    )
    assert bound in capsys.readouterr().out.splitlines()
    # Four items at once, each sending two extractions, then two threads: 8 unbounded.
    args = _args(tmp_path, plan=str(plan_path), concurrency=4)
    assert _paid(world, adapter, items, args) == 0
    assert bound in capsys.readouterr().out.splitlines()
    assert world.most_ingest_in_flight == 2


def test_extraction_seconds_leave_out_the_wait_for_an_ingest_slot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # One slot for the whole run: timed from the slot, the extractions' clocks never
    # overlap and sum to less than the run's wall time; timed from before the slot, each
    # also counts the calls queued ahead of it.
    monkeypatch.setattr(raw_sessions, "server_pool_size", lambda: 2)
    world = FakeWorld(yields=True)
    adapter = FakeAdapter(world)
    items = [make_item(f"q{i}") for i in range(4)]
    plan_path = _plan(tmp_path, adapter, items, latency_tail=0, full_context=False)
    args = _args(tmp_path, plan=str(plan_path), concurrency=4)
    start = time.perf_counter()
    assert _paid(world, adapter, items, args) == 0
    wall = time.perf_counter() - start
    done = raw_sessions.read_jsonl(tmp_path / "out" / "items.jsonl")
    assert sum(i["ingest"]["extraction_calls"] for i in done) == 8
    assert sum(i["ingest"]["extraction_s"] for i in done) < wall
    capsys.readouterr()


def test_store_fingerprint_counts_every_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, world, out = _stage(tmp_path, capsys)
    done = raw_sessions.read_jsonl(out / "items.jsonl")
    # Each item's two extracted memories carry their sessions' ids.
    assert [i["settle"]["fingerprint_before"]["total"] for i in done] == [2, 2]
    asked = {(b["agent"], b["user_id"], b["session_id"]) for b in world.ops("memory.list")}
    assert asked == {("*", "*", "*")}


def test_preflight_refuses_a_token_that_cannot_erase(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    refused = {"detail": {"code": "AUTH_INSUFFICIENT", "category": "auth"}}
    world.overrides["erasure.request"] = lambda body: httpx.Response(403, json=refused)
    code, printed, world, out = _stage(tmp_path, capsys, world)
    assert code == 2
    probe = next(b["namespace"] for b in world.ops("namespace.register"))
    assert (
        f"erasure: erasure.request refused (403) for {probe}: the bench token needs admin on "
        f"the namespaces the run writes, to erase each one; {MINT_HINT.format(org='dev')}"
    ) in printed.splitlines()
    paid = {"calibrate", "anthropic.messages", "judge", "memory.set_from_messages"}
    assert [op for op, _ in world.log if op in paid] == []
    assert _item_namespaces(world) == [] and not (out / "run.json").exists()


def test_paid_run_takes_org_and_model_from_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, printed, world, _ = _stage(
        tmp_path, capsys, plan={"org": "acme"}, token=jwt({**CLAIMS, "org": "acme"})
    )
    assert code == 0, printed
    orgs = {b["org"] for op, b in world.log if isinstance(b, dict) and "org" in b}
    assert orgs == {"acme"}
    models = {b["model"] for op, b in world.log if op.startswith("anthropic.")}
    assert models == {MODEL}
    judged = {b["model"] for op, b in world.log if op == "judge"}
    assert judged == {MODEL}


def test_paid_run_writes_plan_copy_and_run_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, printed, _, out = _stage(tmp_path, capsys)
    assert code == 0
    plan_path = tmp_path / "plans" / "lme.json"
    assert (out / "plan.json").read_bytes() == plan_path.read_bytes()
    run_json = json.loads((out / "run.json").read_text())
    assert run_json["base_url"] == BASE and run_json["cap_source"] == "plan_high"
    assert run_json["plan_sha256"] == hashlib.sha256(plan_path.read_bytes()).hexdigest()
    resume = next(line for line in printed.splitlines() if line.startswith("resume after"))
    assert resume == (
        "resume after an interruption: PYTHONPATH=$PWD .venv/bin/python bench/longmemeval.py "
        f"--answerer agent --dataset data.json --base-url {BASE} --resume {out}"
    )
    assert "--model" not in resume and "--org" not in resume
    journal = raw_sessions.read_jsonl(out / "spend.jsonl")
    keys = [line["key"] for line in journal if line["op"] == "reserve"]
    plan = json.loads(plan_path.read_text())
    assert keys == [CALIBRATION_KEY, *plan["items"], *(f"fc:{i}" for i in plan["items"])]


def test_paid_run_in_make_layout_prints_make_resume(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, printed, _, _ = _stage(
        tmp_path,
        capsys,
        plan={"plan_out": str(tmp_path / "plan-lme.json")},
        out=str(tmp_path / "lme"),
    )
    assert code == 0, printed
    command = f"make bench-raw-vs-extracted STAGE=lme RESUME=1 OUT={tmp_path} LOOM_BASE_URL={BASE}"
    assert f"resume after an interruption: {command}" in printed.splitlines()
    run_json = json.loads((tmp_path / "lme" / "run.json").read_text())
    assert run_json["resume_command"] == command
    record = json.loads((tmp_path / "lme" / "record.json").read_text())
    assert record["spent_before"] == [] and record["base_url"] == BASE
    # The next stage's command writes out OUT and LOOM_BASE_URL, as the resume command does.
    assert (
        f"next: the BEAM stage (make bench-raw-vs-extracted STAGE=beam OUT={tmp_path} "
        f"LOOM_BASE_URL={BASE}), then PYTHONPATH=$PWD .venv/bin/python -m bench.raw_sessions "
        f"decide {tmp_path / 'lme' / 'record.json'} "
    ) in printed
    # A BEAM 500K resume starts the 100K run too, so its make form carries the stage cap.
    beam = dataclasses.replace(FakeAdapter(FakeWorld()), harness="beam", command_args="")
    big = {"stage": "beam", "scale": "500K"}
    beam_resume = f"make bench-raw-vs-extracted STAGE=beam RESUME=1 OUT={tmp_path} "
    beam_resume += f"LOOM_BASE_URL={BASE}"
    capped = spend_cap(2900.0, 3200.0, [])
    assert raw_sessions.resume_command(beam, big, BASE, tmp_path / "beam-500k", capped) == (
        f"{beam_resume} MAX_SPEND_USD=3200"
    )
    planned = spend_cap(2900.0, None, [])
    assert raw_sessions.resume_command(beam, big, BASE, tmp_path / "beam-500k", planned) == (
        beam_resume
    )
    # The 100K run's cap is in its run.json; its resume starts nothing after it.
    small = {"stage": "beam", "scale": "100K"}
    seeded = spend_cap(400.0, 3200.0, [("500k/record.json", 2900.0)])
    assert raw_sessions.resume_command(beam, small, BASE, tmp_path / "beam-100k", seeded) == (
        beam_resume
    )


def test_ingest_indexes_msg_id_and_orders_ts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, world, _ = _stage(tmp_path, capsys)
    ns = _item_namespaces(world)[0]
    imports = [b for b in world.ops("conversation.import") if b["namespace"] == ns]
    assert len(imports) == 4
    for b in imports:
        thread, k = b["msg_id"].rsplit(":", 1)
        assert b["thread_id"] == thread and len(k) == 5
        assert b["ts"].endswith("+00:00") and b["source_class"] == "imported"
    register = next(b for b in world.ops("namespace.register") if b["namespace"] == ns)
    assert "capture_generation_io" not in register
    # set_logging before the first import; each thread's turns in order, a second apart.
    assert (
        _positions(world, "conversation.set_logging", ns)[0]
        < _positions(world, "conversation.import", ns)[0]
    )


def test_imports_turns_of_a_thread_sequentially(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, world, _ = _stage(tmp_path, capsys)
    ns = _item_namespaces(world)[0]
    by_thread: dict[str, list[dict[str, Any]]] = {}
    for b in world.ops("conversation.import"):
        if b["namespace"] == ns:
            by_thread.setdefault(b["thread_id"], []).append(b)
    for turns in by_thread.values():
        assert [t["msg_id"] for t in turns] == sorted(t["msg_id"] for t in turns)
        assert [t["ts"] for t in turns] == sorted(t["ts"] for t in turns)
    bodies = {
        b["session_id"] for b in world.ops("memory.set_from_messages") if b["namespace"] == ns
    }
    assert bodies == set(by_thread)  # thread_id = the write body's session_id


@pytest.mark.parametrize(
    ("reply", "broken", "reason"),
    [
        ({"stored": False, "reason": "duplicate", "indexed": True}, "", "duplicate"),
        ({"stored": False, "reason": "logging_disabled"}, "turns_not_stored", "logging_disabled"),
    ],
)
def test_duplicate_on_retry_counts_stored(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    reply: dict[str, Any],
    broken: str,
    reason: str,
) -> None:
    world = FakeWorld()
    world.overrides["conversation.import"] = _on_items(lambda b: httpx.Response(200, json=reply))
    _stage(tmp_path, capsys, world)
    done = raw_sessions.read_jsonl(tmp_path / "out" / "items.jsonl")
    assert {i["broken"] for i in done} == {broken}
    assert all(i["ingest"]["reasons"] == {reason: 4} for i in done)


def test_logging_disabled_marks_item_broken(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    world.overrides["conversation.import"] = _on_items(
        lambda b: httpx.Response(200, json={"stored": False, "reason": "logging_disabled"})
    )
    code, printed, _, out = _stage(tmp_path, capsys, world)
    record = json.loads((out / "record.json").read_text())
    assert record["analysis"]["broken"] == {"turns_not_stored": 2}
    assert record["ingest_totals"]["logging_disabled"] == 8
    assert code == 3 and "withheld: gate" in printed
    code, lines = stage_check(record, out)
    assert code == 3 and any("of items broken" in line for line in lines)


def test_thread_id_must_match_session_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    adapter = FakeAdapter(world)
    item = make_item("q1")
    bodies = (dict(item.write_bodies[0], session_id="other"), item.write_bodies[1])
    items = [dataclasses.replace(item, write_bodies=bodies), make_item("q2")]
    plan_path = _plan(tmp_path, adapter, items)
    _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path)))
    done = {i["item"]: i for i in raw_sessions.read_jsonl(tmp_path / "out" / "items.jsonl")}
    assert done["q1"]["broken"] == "thread_id_mismatch" and done["q2"]["broken"] == ""


def test_high_sensitivity_turn_counted_not_broken(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()

    def sensitive(body: dict[str, Any]) -> httpx.Response | None:
        if body["msg_id"].endswith(":00001"):
            world.turns[(body["namespace"], body["thread_id"])].append(body)
            return httpx.Response(
                200, json={"stored": True, "indexed": False, "not_indexed": "sensitive"}
            )
        return None

    world.overrides["conversation.import"] = _on_items(sensitive)
    _stage(tmp_path, capsys, world)
    done = raw_sessions.read_jsonl(tmp_path / "out" / "items.jsonl")
    assert all(i["broken"] == "" for i in done)
    assert all(i["settle"]["not_indexed"] == {"sensitive": 2, "embed_failed": 0} for i in done)
    assert all(i["settle"]["turns_indexed"] == 2 for i in done)


@pytest.mark.parametrize(("failures", "broken"), [(1, ""), (2, "turns_unindexed")])
def test_unembedded_turns_mark_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failures: int, broken: str
) -> None:
    world = FakeWorld()
    seen: dict[tuple[str, str], int] = {}

    def embed_failed(body: dict[str, Any]) -> httpx.Response | None:
        key = (body["namespace"], body["msg_id"])
        seen[key] = seen.get(key, 0) + 1
        if body["msg_id"].endswith("-a:00000") and seen[key] <= failures:
            return httpx.Response(200, json={"stored": True, "indexed": False})
        return None

    world.overrides["conversation.import"] = _on_items(embed_failed)
    _stage(tmp_path, capsys, world)
    done = raw_sessions.read_jsonl(tmp_path / "out" / "items.jsonl")
    assert {i["broken"] for i in done} == {broken}
    assert all(i["settle"].get("reimported", 1) == 1 for i in done)


def test_store_change_during_loops_flagged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    counts: dict[str, int] = {}

    def growing(body: dict[str, Any]) -> httpx.Response:
        counts[body["namespace"]] = counts.get(body["namespace"], 0) + 1
        return httpx.Response(
            200, json={"total": counts[body["namespace"]], "namespace_version": 1}
        )

    world.overrides["memory.list"] = _on_items(growing)
    _, printed, _, out = _stage(tmp_path, capsys, world)
    rows = raw_sessions.read_jsonl(out / "rows.jsonl")
    assert all(r["store_changed"] for r in rows)
    record = json.loads((out / "record.json").read_text())
    assert record["analysis"]["store_changed_share"] == 1.0
    assert "store changed during loops: 100.0% of items" in printed


def test_tail_items_run_with_no_ingest_in_flight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld(yields=True)  # the items' requests interleave
    adapter = FakeAdapter(world)
    items = [make_item(f"q{i}") for i in range(6)]
    plan_path = _plan(tmp_path, adapter, items, latency_tail=50, full_context=False)
    plan = json.loads(plan_path.read_text())
    tail = plan["latency_tail_items"]
    assert tail == plan["items"][3:]  # capped at half the items
    capsys.readouterr()
    _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path), concurrency=4))
    rows = raw_sessions.read_jsonl(tmp_path / "out" / "rows.jsonl")
    traced = [e for r in rows if r["item"] in tail for e in r["trace"]]
    assert {r["item"] for r in rows} >= set(tail) and traced
    assert [e["ingest_inflight"] for e in traced] == [0] * len(traced)


def test_observed_model_guard_withholds(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, printed, world, out = _stage(tmp_path, capsys, FakeWorld(server_model="claude-haiku-5-5"))
    assert code == 3
    assert (
        "withheld: model_policy: the server ran claude-haiku-5-5 for memory.set_from_messages "
        "on the first item" in printed
    )
    assert raw_sessions.read_jsonl(out / "rows.jsonl") == []
    record = json.loads((out / "record.json").read_text())
    assert record["stage_health"]["model_policy"]
    assert set(world.erased) >= set(_item_namespaces(world))  # erased on the way out


def test_loops_wait_for_the_model_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The guard sees no row until the second item has settled too: that item waits for
    # the verdict instead of starting paid loops on a run the verdict withholds.
    monkeypatch.setattr(raw_sessions, "GUARD_TIMEOUT_S", 5.0)
    world = FakeWorld(server_model="claude-haiku-5-5")

    def late(body: dict[str, Any]) -> httpx.Response | None:
        settled = {b["namespace"] for op, b in world.log if op == "memory.list"}
        return httpx.Response(200, json={"rows": []}) if len(settled) < 2 else None

    world.overrides["cost.summary"] = late
    code, printed, world, _ = _stage(tmp_path, capsys, world, concurrency=2)
    assert code == 3 and "withheld: model_policy: the server ran claude-haiku-5-5" in printed
    assert [b for op, b in world.log if op == "anthropic.messages" and "tools" in b] == []


def test_model_guard_withholds_when_no_llm_call_shows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    world.overrides["cost.summary"] = lambda body: httpx.Response(200, json={"rows": []})
    code, printed, _, out = _stage(tmp_path, capsys, world)
    assert code == 3
    assert (
        "withheld: model_policy: no server LLM call recorded for the first item within 0 s; "
        "the guard could not check the extraction model"
    ) in printed
    assert raw_sessions.read_jsonl(out / "rows.jsonl") == []
    record = json.loads((out / "record.json").read_text())
    assert record["stage_health"]["model_policy"]


def test_one_dollar_cap_refuses_first_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, printed, world, out = _stage(tmp_path, capsys, max_spend_usd=1.0)
    assert code == 3
    assert "withheld: spend_cap (judge_calibration): $2.00 needed, $1.00 left of $1.00" in printed
    assert _item_namespaces(world) == [] and not any(op == "calibrate" for op, _ in world.log)
    record = json.loads((out / "record.json").read_text())
    assert record["spend_cap_stop"] == "calibration"
    code, lines = stage_check(record, out)
    assert code == 3 and "at the judge calibration, before any gate item" in lines[0]


def test_spend_cap_exits_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = FakeWorld()
    adapter = FakeAdapter(world)
    items = [make_item("q1"), make_item("q2")]
    plan_path = _plan(tmp_path, adapter, items)
    plan = json.loads(plan_path.read_text())
    first = plan["items"][0]
    # The calibration leaves just the first item's reservation; its actual cost uses part.
    adapter.calibration_usd = 2.0 - plan["item_high_usd"][first] - 0.001
    code = _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path), max_spend_usd=2.0))
    printed = capsys.readouterr().out
    assert code == 3
    second = plan["items"][1]
    assert f"withheld: spend_cap ({second})" in printed
    assert not any(op == "full_context" for op, _ in world.log)
    record = json.loads((tmp_path / "out" / "record.json").read_text())
    assert record["spend_cap_stop"] == "items"
    assert stage_check(record, tmp_path / "out")[0] == 3


def test_erase_on_exception(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = FakeWorld()

    def crash(body: dict[str, Any]) -> httpx.Response:
        raise Killed

    world.overrides["memory.set_from_messages"] = _on_items(crash)
    with pytest.raises(Killed):
        _stage(tmp_path, capsys, world)
    probe = next(b["namespace"] for b in world.ops("namespace.register"))
    assert set(world.erased) == {probe, *_item_namespaces(world)}


# ------------------------------------------------------------------ dry run and plan


def test_dry_prints_next_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_network(*a: Any, **k: Any) -> Any:
        raise AssertionError("a dry run sent a request")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    monkeypatch.setattr(httpx.Client, "send", no_network)
    world = FakeWorld()
    plan_path = _plan(tmp_path, FakeAdapter(world), [make_item("q1"), make_item("q2")])
    lines = capsys.readouterr().out.splitlines()
    assert (
        plan_path.with_suffix(".ids").read_text().split()
        == json.loads(plan_path.read_text())["items"]
    )
    assert lines[-1] == (
        "next (paid; needs the owner's yes): PYTHONPATH=$PWD .venv/bin/python "
        f"bench/longmemeval.py --answerer agent --dataset data.json --base-url {BASE} "
        f"--plan {plan_path} --out {tmp_path / 'out'}"
    )
    assert world.log == []


def test_dry_in_make_layout_prints_make_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    items = [make_item("q1"), make_item("q2")]
    plan_out = str(tmp_path / "plan-lme.json")
    plan_path = _plan(tmp_path, FakeAdapter(FakeWorld()), items, plan_out=plan_out)
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "next (paid; needs the owner's yes): make bench-raw-vs-extracted STAGE=lme "
        f"OUT={tmp_path} LOOM_BASE_URL={BASE}",
        "  or: PYTHONPATH=$PWD .venv/bin/python bench/longmemeval.py --answerer agent "
        f"--dataset data.json --base-url {BASE} --plan {plan_path} --out {tmp_path / 'lme'}",
    ]
    # The 100K plan's direct form counts the 500K run's spend, as the make target does.
    beam = dataclasses.replace(FakeAdapter(FakeWorld()), harness="beam", command_args="")
    plan = {"stage": "beam", "scale": "100K"}
    lines = raw_sessions.next_lines(beam, plan, BASE, tmp_path / "plan-beam-100k.json", tmp_path)
    assert lines[1] == (
        f"  or: PYTHONPATH=$PWD .venv/bin/python bench/beam.py --answerer agent --base-url "
        f"{BASE} --plan {tmp_path / 'plan-beam-100k.json'} --out {tmp_path / 'beam-100k'} "
        f"--spent-before {tmp_path / 'beam-500k' / 'record.json'}"
    )


def test_plan_lists_arms_model_estimate_and_internal_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plan(tmp_path, FakeAdapter(FakeWorld()), [make_item("q1"), make_item("q2")], aa=True)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "stage lme (LongMemEval-S), org dev"
    assert lines[1] == (
        "arms: extracted [loom_memory_search] | raw_sessions [loom_conversation_search, "
        "loom_conversation_get] | both [all three]"
    )
    assert lines[2] == "A/A: raw_sessions_aa (raw_sessions again) on 2 items"
    assert lines[3].startswith(f"model: {MODEL} for the agent, the judge and every server")
    assert re.match(
        r"items 2, repeats 1; estimate \$.+ \(items .+, calibration up to \$2, ", lines[4]
    )
    assert raw_sessions.INTERNAL_LINE in lines


def test_extraction_estimate_prices_prompt_text_and_output() -> None:
    # An item the size of a LongMemEval-S one: 45 sessions, 490,000 characters.
    turn = Turn("user", "x" * 490_000, datetime(2023, 5, 1, tzinfo=UTC), "s:0")
    bodies = tuple({"session_id": f"s{k}"} for k in range(45))
    item = DatasetItem("i", "i", bodies, (Thread("s", "Session", (turn,)),), ())
    # Input 45 × 26,600 + 490,000 × 2.0 = 2,177,000 tokens. Low: 88% of it read from the
    # cache, the rest written to it, and 0.44 output tokens a character; high: 70% and 0.72.
    low = turn_cost_usd(
        MODEL,
        input_tokens=0,
        output_tokens=215_600,
        cache_read_tokens=1_915_760,
        cache_creation_5m_tokens=261_240,
    )
    high = turn_cost_usd(
        MODEL,
        input_tokens=0,
        output_tokens=352_800,
        cache_read_tokens=1_523_900,
        cache_creation_5m_tokens=653_100,
    )
    assert raw_sessions.extraction_estimate(item, MODEL) == pytest.approx((low, high))
    assert low == pytest.approx(3.0007, abs=1e-4) and high == pytest.approx(5.3131, abs=1e-4)


def test_plan_flag_mismatch_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, printed, world, _ = _stage(
        tmp_path,
        capsys,
        model="claude-opus-5-5",
        repeats=3,
        agent_arms=["extracted", "raw_sessions"],
    )
    assert code == 2 and world.log == []
    assert (
        "plan: --model claude-opus-5-5 differs from the plan (claude-sonnet-5-5); drop it (make: "
        "leave MODEL unset) to run the plan's value, or write new plans with it (--dry --model "
        "claude-opus-5-5; make: DRY=1 MODEL=claude-opus-5-5)"
    ) in printed
    assert "plan: --repeats 3 differs from the plan (1); drop the flag, the plan sets it" in printed
    assert "plan: --agent-arms extracted,raw_sessions differs from the plan" in printed


def test_plan_flags_given_again_with_the_plans_values_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, printed, _, _ = _stage(
        tmp_path,
        capsys,
        model=MODEL,
        org="dev",
        repeats=1,
        agent_arms=["raw_sessions", "both", "extracted"],
    )
    assert code == 0, printed


def test_plan_hash_mismatch_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = FakeWorld()
    adapter = FakeAdapter(world)
    items = [make_item("q1"), make_item("q2")]
    plan_path = _plan(tmp_path, adapter, items)
    plan = json.loads(plan_path.read_text())
    plan["system_prompt_sha256"] = "0" * 64
    plan_path.write_text(json.dumps(plan))
    capsys.readouterr()
    assert _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path))) == 2
    assert "plan: system_prompt_sha256 at this checkout differs" in capsys.readouterr().out
    assert world.log == []


def test_plan_with_other_loop_limits_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    adapter = FakeAdapter(world)
    items = [make_item("q1"), make_item("q2")]
    plan_path = _plan(tmp_path, adapter, items)
    plan = json.loads(plan_path.read_text())
    assert raw_sessions.plan_limits(plan) == LoopLimits()
    plan["limits"]["tool_calls"] += 1
    plan_path.write_text(json.dumps(plan))
    capsys.readouterr()
    assert _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path))) == 2
    assert "plan: limits at this checkout differs" in capsys.readouterr().out
    assert world.log == []


def test_missing_plan_file_names_dry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = FakeWorld()
    missing = tmp_path / "plans" / "nope.json"
    assert _paid(world, FakeAdapter(world), [], _args(tmp_path, plan=str(missing))) == 2
    assert capsys.readouterr().out.strip() == (
        f"plan: {missing} not found; write it first with --dry --plan-out {missing}, with the "
        "--model, --org and --stage the run should use"
    )
    # In the make layout, the line names the dry run that writes every plan there.
    missing = tmp_path / "fresh" / "plan-lme.json"
    assert _paid(world, FakeAdapter(world), [], _args(tmp_path, plan=str(missing))) == 2
    assert capsys.readouterr().out.strip() == (
        f"plan: {missing} not found; write it first with --dry --plan-out {missing}, with the "
        "--model, --org and --stage the run should use (make: make bench-raw-vs-extracted "
        f"DRY=1 OUT={missing.parent}, with the MODEL and ORG the stage should use)"
    )


# ------------------------------------------------------------------ preflight and probe


def test_preflight_refuses_token_without_measurement_claims() -> None:
    hint = MINT_HINT.format(org="dev")
    assert token_claims_refusals("not-a-jwt", "dev") == [
        f"token: the bench token must carry consumer=eval-… (it is not a JWT); {hint}"
    ]
    lines = token_claims_refusals(jwt({"org": "other", "namespaces": ["*"]}), "dev")
    assert lines[:-1] == [
        "token: the bench token must carry consumer=eval-… (it has none)",
        "token: the bench token must carry traffic_class=bench (it has none)",
        "token: org claim other is not --org dev",
    ]
    assert lines[-1] == f'token: the bench token must carry a namespace named before "*"; {hint}'
    assert token_claims_refusals(jwt(CLAIMS), "dev") == []


def test_mint_hint_parses_and_mints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server import cli
    from server.auth import keyring
    from server.cli import access
    from server.settings import settings

    secret = "unit-test-secret-for-the-bench-mint-hint"
    monkeypatch.setenv("LOOM_JWT_SECRET", secret)
    monkeypatch.setattr(settings, "jwt_secret", secret, raising=False)
    monkeypatch.setattr(access, "run_connected", lambda run, **_declared: asyncio.run(run(None)))
    monkeypatch.setattr(keyring, "load_for_connected_mint", AsyncMock())
    monkeypatch.setattr("server.cli._ch.check_acceptance", AsyncMock())
    argv = shlex.split(MINT_HINT.format(org="dev").removeprefix("mint it with: "))
    assert argv[0] == "loom"
    assert cli.main(argv[1:]) == 0
    token = capsys.readouterr().out.split()[-1]
    assert token_claims_refusals(token, "dev") == []


def _probe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], op: str, reply: Any
) -> tuple[int, str, FakeWorld]:
    world = FakeWorld()
    world.overrides[op] = lambda body: (
        httpx.Response(200, json=reply) if isinstance(reply, dict) else reply
    )
    code, printed, world, _ = _stage(tmp_path, capsys, world)
    return code, printed, world


@pytest.mark.parametrize(
    ("op", "reply", "line"),
    [
        (
            "conversation.set_logging",
            httpx.Response(403, json={"detail": "forbidden"}),
            "conversation.set_logging refused (403) for longmemeval-probe-",
        ),
        (
            "conversation.import",
            {"stored": False, "reason": "deleted"},
            "retention: imports dated 2023-05-01 are dropped (effective retention 0 days)",
        ),
        (
            "conversation.import",
            {"stored": True},
            "surface: conversation.import replies carry no indexed field",
        ),
        (
            "conversation.search",
            {"hits": [{"ref": "session:probe#1"}], "ignored_args": ["search_mode", "phrase"]},
            "surface: conversation.search ignores search_mode (ignored_args: search_mode)",
        ),
        (
            "conversation.search",
            {"hits": [{"ref": "session:probe#0"}]},
            "surface: conversation.search refs are not 1-based (got #0)",
        ),
        (
            "conversation.get",
            {"turns": [{"content": "x"}, {"content": "y"}], "ignored_args": ["ref", "window"]},
            "surface: conversation.get ignores ref or window",
        ),
        (
            "memory.search",
            httpx.Response(422, json={"detail": [{"loc": ["body", "rerank"], "msg": "no"}]}),
            "surface: memory.search refused the harness's forced arguments (422)",
        ),
    ],
)
def test_probe_refuses_old_surface(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], op: str, reply: Any, line: str
) -> None:
    code, printed, world = _probe(tmp_path, capsys, op, reply)
    assert code == 2 and line in printed, printed
    assert _item_namespaces(world) == []
    assert not (tmp_path / "out" / "run.json").exists()  # refused before the folder
    assert world.erased  # the probe namespace still goes


# ------------------------------------------------------------------ shipped arms

PREFIX = claude_code()["tool_prefix"]
SHIPPED_ARMS = ["extracted", "raw_sessions", "both", "shipped"]


@pytest.fixture
def hooks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, str, dict[str, Any]]]:
    """The plugin's hooks, stubbed (test_bench_agent_arms.py runs the real ones with node):
    the primer names a memory, the prompt recall the gold turn's ref."""
    calls: list[tuple[Any, str, dict[str, Any]]] = []

    async def run_event(env: Any, event: str, payload: Any, sem: Any) -> HookOutput:
        calls.append((env, event, dict(payload)))
        assert sem is not None and (env.home / "work").is_dir()
        if event == "SessionStart":
            return HookOutput("# Loom memory primer — project: work", ms=12)
        item = payload["prompt"].split()[-1].rstrip("?")  # "What did I drink in q1?"
        return HookOutput(f"Loom recall for this prompt:\n- [session:{item}-a#1] tea", ms=8)

    async def node_runs() -> bool:
        return True

    monkeypatch.setattr(raw_sessions, "run_event", run_event)
    monkeypatch.setattr(raw_sessions, "_node_runs", node_runs)
    return calls


def _shipped_stage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], world: FakeWorld | None = None, **plan: Any
) -> tuple[int, str, FakeWorld, Path]:
    flags = {"agent_arms": SHIPPED_ARMS, "listing_ab": True, **plan}
    return _stage(tmp_path, capsys, world, plan=flags)


def test_shipped_stage_runs_hooks_listing_and_mcp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hooks: list[Any]
) -> None:
    code, printed, world, out = _shipped_stage(tmp_path, capsys)
    assert code == 0, printed
    plan = json.loads((tmp_path / "plans" / "lme.json").read_text())
    shipped = plan["arms"]["shipped"]
    assert shipped["upfront"] == [TOOL_SEARCH]
    assert shipped["deferred"] == len(plugin_descriptors()) == len(shipped["listing_tools"])
    assert shipped["hooks"] == [
        "SessionStart: node <plugin>/hooks/loom-session-start.mjs SessionStart",
        "UserPromptSubmit: node <plugin>/hooks/loom-record.mjs UserPromptSubmit",
    ]
    assert plan["arms"]["shipped_listed"]["added"]["tool"] == PREFIX + CONVERSATION_SEARCH
    assert plan["shipped_system_prompt_sha256"] and plan["claude_code_fixture_sha256"]
    assert sorted(plan["listing_items"]) == ["q1", "q2"]
    rows = raw_sessions.read_jsonl(out / "rows.jsonl")
    ns = {i["item"]: i["namespace"] for i in raw_sessions.read_jsonl(out / "items.jsonl")}
    loops = [r for r in rows if r["arm"] in ("shipped", "shipped_listed")]
    assert sorted((r["item"], r["arm"]) for r in loops) == [
        ("q1", "shipped"),
        ("q1", "shipped_listed"),
        ("q2", "shipped"),
        ("q2", "shipped_listed"),
    ]
    for r in loops:
        assert r["label"] == "CORRECT" and r["turn_reached"] and r["first_turn_loom_call"]
        assert (r["tool_search_calls"], r["calls"], r["tool_errors"]) == (1, 1, 0)
        assert r["calls_by_tool"] == {TOOL_SEARCH: 1, PREFIX + "loom_search": 1}
        assert r["hooks"]["UserPromptSubmit"]["refs"] == [f"session:{r['item']}-a#1"]
        assert r["evidence_touched"] and r["first_search_gold"] is True
    # One fresh home per question, removed after its loop; the hooks ran in the item's
    # namespace with the question as the prompt.
    homes = {env.home for env, _, _ in hooks}
    assert len(homes) == len(loops) and not any(h.exists() for h in homes)
    assert {(env.namespace, p.get("prompt")) for env, e, p in hooks if e == "UserPromptSubmit"} == {
        (ns[i], f"What did I drink in {i}?") for i in ("q1", "q2")
    }
    # Each loop's hooks ran on the token minted for its item, never the bench token, whose
    # reads fan out over every item namespace the run registered.
    assert len(hooks) == 2 * len(loops)
    for env, event, _ in hooks:
        assert world.minted[hook_variables(env, event)["LOOM_API_KEY"]] == env.namespace
    # MCP as Claude Code opens it: the plugin headers and the writer label; every session
    # ended. The preflight reads the listing on the bench token and tries an item token on
    # the probe namespace; each question opens its session on its item's token.
    inits = world.ops("mcp.initialize")
    assert len(inits) == len(loops) + 2
    assert all(i["headers"]["x-loom-tool-loading"] == "on-demand" for i in inits)
    assert all(i["params"]["clientInfo"]["name"] == "lme-bench" for i in inits)
    bench, probe_token, *loop_tokens = [i["headers"]["authorization"] for i in inits]
    probe_ns = next(n for n in world.kinds if "-probe-" in n)
    assert bench == f"Bearer {jwt(CLAIMS)}"
    assert world.default_namespace(probe_token) == probe_ns
    assert sorted(world.default_namespace(t) for t in loop_tokens) == sorted(
        [ns["q1"], ns["q2"]] * 2
    )
    calls = [c["params"] for c in world.ops("mcp.tools/call")]
    listed, token_probe, *searches = calls
    assert listed["name"] == CONVERSATION_SEARCH  # the listed arm's tool, checked at preflight
    assert token_probe == {
        "name": "loom_search",
        "arguments": {"query": "probe", "namespace": probe_ns, "namespace_scope": "this"},
    }
    assert sorted(c["arguments"]["namespace"] for c in searches) == sorted([ns["q1"], ns["q2"]] * 2)
    assert all(c["arguments"]["namespace_scope"] == "this" for c in searches)
    assert [d["session"] for d in world.ops("mcp.delete")] == [MCP_SESSION] * len(inits)
    # `loom_search` searched each item's namespace, never the bench token's own.
    assert [world.received[ns[i]]["search.query"] for i in ("q1", "q2")] == [2, 2]
    assert world.received[CLAIMS["namespaces"][0]]["search.query"] == 0
    # One writer token per item namespace, registered as memory so it defaults there, each
    # revoked before its namespace is erased.
    minted = world.ops("me/service_accounts.create")
    assert sorted(b["namespaces"] for b in minted) == sorted([[probe_ns], [ns["q1"]], [ns["q2"]]])
    assert all((b["role"], b["ttl_days"]) == ("writer", 1) for b in minted)
    assert sorted(world.revoked) == sorted(b["name"] for b in minted)
    assert {world.kinds[n] for n in (probe_ns, ns["q1"], ns["q2"])} == {"memory"}
    for i in ("q1", "q2"):
        revoked = world.log.index(("me/service_accounts.revoke", {"name": f"{ns[i]}-shipped"}))
        assert revoked < _positions(world, "erasure.request", ns[i])[0]
    # The model requests carry Claude Code's beta header, the neutral prompt and the
    # hooks' context after the question.
    beta = claude_code()["request"]["headers"]["anthropic-beta"]
    asked = [b for op, b in world.log if op == "anthropic.messages" and "tools" in b]
    shipped_asks = [b for b in asked if any(t["name"] == TOOL_SEARCH for t in b["tools"])]
    assert len(shipped_asks) == 3 * len(loops)
    assert all(b["system"][0]["text"] == SHIPPED_SYSTEM_PROMPT for b in shipped_asks)
    context = shipped_asks[0]["messages"][1]
    assert context["role"] == claude_code()["context_message"]["role"]
    assert "Loom memory primer" in context["content"][0]["text"]
    assert sum(h.get("anthropic-beta") == beta for h in world.anthropic_headers) >= len(
        shipped_asks
    )
    record = json.loads((out / "record.json").read_text())
    a = record["analysis"]
    assert a["proofs"]["shipped"]["passed"] and a["proofs"]["shipped_listed"]["passed"]
    assert a["arms"]["shipped"]["delivery"]["first_turn_loom_call"] == 1.0
    assert "shipped       hook: recall block on 100% of questions" in printed
    assert "listing (2 items × 1): shipped_listed − shipped" in printed


def test_shipped_refusal_of_forced_field_refused_at_preflight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hooks: list[Any]
) -> None:
    """A server that refuses the scope the dispatcher forces refuses the item token's probe
    search, which sends it as a loop does: the run stops before any paid call, naming the
    field, not the token."""
    world = FakeWorld()
    world.mcp_refused = {"loom_search": "namespace_scope"}
    code, printed, world, _ = _shipped_stage(tmp_path, capsys, world, listing_ab=False)
    assert code == 2
    assert (
        "surface: loom_search over MCP refused the field namespace_scope a shipped loop sends"
        in printed
    ), printed
    assert _item_namespaces(world) == []
    assert len(world.revoked) == 1  # the probe's token


def _no_default(body: dict[str, Any]) -> httpx.Response:
    """A mint whose token gets no default namespace, as for a namespace of kind bench."""
    reply = {"token": "token-x", "name": body["name"], "namespaces": body["namespaces"]}
    return httpx.Response(200, json={**reply, "saves_to": ""})


def _mint_refused(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(403, json={"detail": {"code": "AUTH_INSUFFICIENT"}})


@pytest.mark.parametrize(
    ("override", "line", "minted"),
    [
        (_no_default, "defaults to no namespace, so loom_search would not search the item", 1),
        (
            _mint_refused,
            "surface: the bench token could not mint a token for longmemeval-probe-",
            0,
        ),
    ],
)
def test_item_token_without_the_item_as_default_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    hooks: list[Any],
    override: Callable[[dict[str, Any]], httpx.Response],
    line: str,
    minted: int,
) -> None:
    """A shipped loop's `loom_search` searches its token's default namespace, so a token
    that does not default to the item's would search an empty one on every loop: refused
    before any paid call, and a token that was minted is revoked."""
    world = FakeWorld()
    world.overrides["me/service_accounts.create"] = override
    code, printed, world, _ = _shipped_stage(tmp_path, capsys, world, listing_ab=False)
    assert code == 2 and line in printed, printed
    assert _item_namespaces(world) == []
    names = [b["name"] for b in world.ops("me/service_accounts.create")]
    assert world.revoked == names[:minted]


def test_item_token_kept_when_its_default_is_not_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hooks: list[Any]
) -> None:
    """A mint reply whose `saves_to` is null, a default the server could not read just
    then, keeps the token: its claim already names the item, and the shipped loops run on
    it. Each token is revoked once, after its loops."""
    world = FakeWorld()

    def unread_default(body: dict[str, Any]) -> httpx.Response:
        reply = world._me_service_accounts_create(body)
        return httpx.Response(200, json={**reply, "saves_to": None})

    world.overrides["me/service_accounts.create"] = unread_default
    code, printed, world, out = _shipped_stage(tmp_path, capsys, world, listing_ab=False)
    assert code == 0, printed
    rows = raw_sessions.read_jsonl(out / "rows.jsonl")
    shipped = [r for r in rows if r["arm"] == "shipped"]
    assert len(shipped) == 2 and all(r["label"] == "CORRECT" for r in shipped), shipped
    assert sorted(world.revoked) == sorted(
        b["name"] for b in world.ops("me/service_accounts.create")
    )


def test_item_token_searching_elsewhere_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    hooks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server whose `loom_search` over MCP does not search the token's default namespace
    is refused before any paid call, naming what it searched."""
    world = FakeWorld()
    monkeypatch.setattr(world, "default_namespace", lambda authorization: "elsewhere")
    code, printed, world, _ = _shipped_stage(tmp_path, capsys, world, listing_ab=False)
    assert code == 2
    assert re.search(
        r"surface: loom_search over MCP with a token for \S+ searched elsewhere", printed
    )
    assert _item_namespaces(world) == []
    assert len(world.revoked) == 1  # the probe's token


def test_item_mint_failure_fails_its_shipped_loops(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hooks: list[Any]
) -> None:
    """A mint that fails for an item (the probe's passed) leaves its shipped loops as
    errors, never as wrong answers; the isolated arms run as before."""
    world = FakeWorld()
    world.overrides["me/service_accounts.create"] = lambda body: (
        None if "-probe-" in body["namespaces"][0] else _mint_refused(body)
    )
    code, printed, world, out = _shipped_stage(tmp_path, capsys, world, listing_ab=False)
    rows = raw_sessions.read_jsonl(out / "rows.jsonl")
    shipped = [r for r in rows if r["arm"] == "shipped"]
    assert len(shipped) == 2, printed
    assert all(
        r["error"].startswith("shipped start failed: item token: the bench") for r in shipped
    )
    assert all(r["label"] == "CORRECT" for r in rows if r["arm"] == "raw_sessions")
    assert len(world.ops("mcp.initialize")) == 2  # the preflight's sessions only


def test_listing_that_differs_from_plan_names_moved_tools(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    hooks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def changed() -> list[dict[str, Any]]:
        tools = plugin_descriptors()
        for t in tools:
            if t["name"] == "loom_search":
                t["description"] += " Now with more."
        return tools

    monkeypatch.setattr(raw_sessions_fakes, "plugin_descriptors", changed)
    code, printed, world, _ = _shipped_stage(tmp_path, capsys, listing_ab=False)
    assert code == 2
    assert "surface: tools/list differs from the plan: changed loom_search; re-run --dry" in printed
    assert _item_namespaces(world) == []


def test_probe_refuses_hidden_search_for_listing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hooks: list[Any]
) -> None:
    world = FakeWorld()
    world.mcp_errors = {CONVERSATION_SEARCH}
    code, printed, _, _ = _shipped_stage(tmp_path, capsys, world)
    assert code == 2
    assert "surface: conversation.search is not callable over MCP" in printed


def test_shipped_shape_checked_with_count_tokens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hooks: list[Any]
) -> None:
    world = FakeWorld()
    world.refuse_tool_references = True
    code, printed, world, _ = _shipped_stage(tmp_path, capsys, world, listing_ab=False)
    assert code == 2
    assert "surface: the API refused the shipped request shape (400)" in printed
    assert _item_namespaces(world) == []


def test_instructions_without_default_namespace_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    hooks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        raw_sessions_fakes, "MCP_INSTRUCTIONS", "This token has no default namespace; pass one."
    )
    code, printed, world, _ = _shipped_stage(tmp_path, capsys, listing_ab=False)
    assert code == 2
    assert re.search(
        r"surface: the server sees no default namespace for a token minted for "
        r"longmemeval-probe-\S+, so its MCP instructions would list namespaces",
        printed,
    ), printed
    assert len(world.revoked) == 1  # the probe's token


def test_node_required_for_shipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    assert asyncio.run(raw_sessions._node_runs()) is False


def test_listing_ab_needs_shipped(tmp_path: Path) -> None:
    args = _args(tmp_path, dry=True, model=MODEL, stage="lme", listing_ab=True)
    args.agent_arms = ["extracted", "raw_sessions"]
    assert agent_flag_refusals(args, {}) == [
        "--listing-ab compares shipped_listed with shipped; add shipped to --agent-arms"
    ]


def test_plan_check_names_moved_listing_tools() -> None:
    plan = {
        "arms": {
            "shipped": {"listing_tools": {PREFIX + "loom_search": "a", PREFIX + "loom_op": "b"}}
        }
    }
    current = {
        "arms": {
            "shipped": {"listing_tools": {PREFIX + "loom_search": "a2", PREFIX + "loom_op": "b"}}
        }
    }
    (line,) = raw_sessions.check_plan(plan, {}, current)
    assert line.startswith(
        "plan: arms at this checkout differs from the plan's (shipped listing: changed loom_search)"
    )


def _shipped_row(
    item: str, *, first: str = "", refs: bool = False, hook: bool = False, **kw: Any
) -> dict[str, Any]:
    trace: list[dict[str, Any]] = [{"tool": TOOL_SEARCH, "op": "", "refs": [], "is_error": False}]
    if first:
        op = "conversation.search" if first == "loom_op" else ""
        trace.append(
            {
                "tool": PREFIX + first,
                "op": op or "search.query",
                "refs": ["session:x#1"] if refs else [],
                "is_error": False,
            }
        )
    return {
        "item": item,
        "question": item,
        "arm": "shipped",
        "qtype": "single-session-assistant",
        "trace": trace,
        "hooks": {"UserPromptSubmit": {"refs": ["session:x#2"] if hook else []}},
        "turn_reached": refs or hook,
        **kw,
    }


def test_wrong_tool_rate() -> None:
    rows = [
        _shipped_row("q1", first="loom_search"),
        _shipped_row("q2", first="loom_memory_get"),
        _shipped_row("q3", first="loom_op"),
        _shipped_row("q4", first="loom_conversation_search"),
        _shipped_row("q5"),  # answered from the hook block: no Loom call
        _shipped_row("q6", first="loom_memory_get", qtype="multi-session"),  # gold is not a turn
    ]
    assert raw_sessions.wrong_tool_rate(rows) == 0.25


def test_first_turn_loom_call_share() -> None:
    called = [
        {"role": "user", "content": []},
        {"role": "assistant", "content": [{"type": "tool_use"}]},
    ]
    answered = [
        {"role": "user", "content": []},
        {"role": "assistant", "content": [{"type": "text"}]},
    ]
    assert raw_sessions.first_turn_called(called) and not raw_sessions.first_turn_called(answered)
    assert not raw_sessions.first_turn_called([])
    rows = [
        {**_shipped_row("q1", first="loom_search", refs=True), "first_turn_loom_call": True},
        {**_shipped_row("q2", hook=True), "first_turn_loom_call": False},
    ]
    for r in rows:
        r.update(
            writes_refused=0,
            hooks={
                "SessionStart": _hook_out(),
                "UserPromptSubmit": {**_hook_out(), **r["hooks"]["UserPromptSubmit"]},
            },
        )
    summary = raw_sessions.shipped_summary(rows)
    assert summary["delivery"]["first_turn_loom_call"] == 0.5
    assert summary["delivery"]["turn_reached"] == 1.0


def _hook_out() -> dict[str, Any]:
    return {"chars": 300, "ms": 900, "timed_out": False, "previewed": False, "refs": []}


def test_shipped_proof_line_names_channels() -> None:
    rows = [_shipped_row(f"q{i}", first="loom_search", refs=True) for i in range(6)]
    rows += [_shipped_row(f"h{i}", hook=True) for i in range(3)]
    rows += [_shipped_row("n0")]
    items = [{"item": r["item"]} for r in rows]
    ids = [r["item"] for r in rows]
    questions = {i: [i] for i in ids}
    plan = {"arms": {"shipped": None}, "items": ids, "aa_items": [], "questions": questions}
    proof = raw_sessions.proofs(rows, items, plan)["shipped"]
    channels = "hook block 3/10, loom_search refs 6/10, loom_op conversation.* 0/10, none 1/10"
    assert proof["used"] == f"turn reached 9/10 ({channels})"
    assert not proof["passed"]
    assert proof["detail"] == f"turns reached the model on 90%: {channels}"
    # Tool searches are not Loom calls: they never count as tool errors.
    assert proof["calls"] == 6


def test_hook_calls_attributed_to_shipped_arms() -> None:
    """Calls cost.summary counted beyond what the harness sent are the hooks': they go to
    the shipped loops, and a tool's calls to the same op still split by call share."""
    construction = {
        "sent": {"conversation.search": 2, "memory.list": 2},
        "query": {
            "conversation.search": {"tokens": 0, "embed_tokens": 40, "cost_usd": 0.004, "ops": 4},
            "context.pack": {"tokens": 0, "embed_tokens": 20, "cost_usd": 0.002, "ops": 2},
            "memory.list": {"tokens": 0, "embed_tokens": 0, "cost_usd": 0.0, "ops": 2},
        },
    }
    hook_calls = raw_sessions.hook_calls_of(construction)
    assert hook_calls == {"conversation.search": 2, "context.pack": 2}
    rows = [
        {"arm": "raw_sessions", "trace": [{"op": "conversation.search"}] * 2},
        {"arm": "shipped", "trace": []},
        {"arm": "shipped_listed", "trace": []},
    ]
    query = construction["query"]
    raw = raw_sessions._attributed_query("raw_sessions", rows, query, hook_calls)
    shipped = raw_sessions._attributed_query("shipped", rows, query, hook_calls)
    assert raw[:2] == (20.0, pytest.approx(0.002))
    assert shipped[:2] == (20.0, pytest.approx(0.002))  # half of the hooks' two ops
    assert shipped[2] == {"conversation.search", "context.pack"}


# ------------------------------------------------------------------ charging


def _with_run(world: FakeWorld, fn: Callable[[Any], Any]) -> Any:
    async def go() -> Any:
        async with httpx.AsyncClient(transport=world.transport()) as client:
            run = raw_sessions.Run(
                adapter=FakeAdapter(world),
                plan={"org": "dev", "model": MODEL, "arms": {}, "items": [], "aa_items": []},
                items={},
                loom=client,
                anthropic=client,
                base_url=BASE,
                token="t",
                out=Path("."),
                ledger=SpendLedger(10.0),
                cap=spend_cap(10.0, None, []),
            )
            return await fn(run)

    return asyncio.run(go())


def test_charge_incomplete_after_timeout() -> None:
    world = FakeWorld()
    world.received["ns1"]["memory.set_from_messages"] = 1

    async def go(run: Any) -> Any:
        run.sent["ns1"]["memory.set_from_messages"] = 1
        run.sent["ns1"]["conversation.import"] = 3  # never shows up
        return await raw_sessions.charge(run, "ns1")

    charged = _with_run(world, go)
    assert charged["complete"] is False
    assert charged["extracted"]["cost_usd"] == pytest.approx(0.01)
    polls = [b for op, b in world.log if op == "cost.summary"]
    assert len(polls) > 2 and polls[0]["group_by"] == ["operation", "model"]


def test_charge_classifies_build_and_query_ops() -> None:
    rows = [
        {"operation": "conversation.import", "tokens": 0, "embed_tokens": 40, "cost_usd": 0.001},
        {"operation": "memory.set_from_messages", "model": MODEL, "tokens": 900, "cost_usd": 0.02},
        {"operation": "memory.consolidate", "model": MODEL, "tokens": 100, "cost_usd": 0.003},
        {"operation": "memory.search", "model": "embed", "embed_tokens": 10, "cost_usd": 0.0001},
        {"operation": "memory.search", "model": MODEL, "tokens": 50, "cost_usd": 0.001},
    ]
    c = raw_sessions.classify(rows)
    assert c["raw"] == {"tokens": 0, "embed_tokens": 40, "cost_usd": 0.001}
    assert c["extracted"]["tokens"] == 1000
    assert c["query"]["memory.search"]["tokens"] == 50
    assert c["server_models_on_reads"] == {"memory.search": [MODEL]}
    assert c["total_usd"] == pytest.approx(0.0251)


def test_query_tokens_split_by_call_share() -> None:
    rows = [
        {"arm": "extracted", "trace": [{"op": "memory.search"}]},
        {"arm": "both", "trace": [{"op": "memory.search"}, {"op": "conversation.search"}]},
    ]
    query = {
        "memory.search": {"tokens": 0, "embed_tokens": 100, "cost_usd": 0.01},
        "conversation.search": {"tokens": 0, "embed_tokens": 60, "cost_usd": 0.006},
    }
    tok, cost, ops = raw_sessions._attributed_query("extracted", rows, query)
    assert (tok, cost, ops) == (50, 0.005, {"memory.search"})
    tok, cost, _ = raw_sessions._attributed_query("both", rows, query)
    assert tok == 110 and cost == pytest.approx(0.011)


def test_break_even_q() -> None:
    assert raw_sessions._break_even(2000, 10, 100, 20) == "Q = 190.0 (raw cheaper below it)"
    assert raw_sessions._break_even(2000, 20, 100, 10) == "never (raw cheaper at every Q)"
    assert raw_sessions._break_even(100, 10, 2000, 20) == "never (extracted cheaper at every Q)"


# ------------------------------------------------------------------ proofs and decomposition


def _call(op: str, **kw: Any) -> dict[str, Any]:
    return {"op": op, "is_error": False, **kw}


def _proofs(rows: list[dict[str, Any]], arms: tuple[str, ...]) -> dict[str, Any]:
    """A LongMemEval plan: each question is its own item."""
    rows = [{"question": r["item"], **r} for r in rows]
    items = sorted({r["item"] for r in rows})
    plan = {"arms": dict.fromkeys(arms), "items": items, "aa_items": []}
    plan["questions"] = {i: [i] for i in items}
    return raw_sessions.proofs(rows, [{"item": i} for i in items], plan)


def test_isolation_breach_withholds_arm() -> None:
    rows = [
        {"arm": "extracted", "item": "q1", "trace": [_call("conversation.search")]},
        {"arm": "raw_sessions", "item": "q1", "trace": [_call("memory.search")]},
    ]
    p = _proofs(rows, ("extracted", "raw_sessions"))
    assert p["extracted"]["detail"] == "isolation: extracted called a conversation op"
    assert p["raw_sessions"]["detail"] == "isolation: raw_sessions called a memory op"


def test_arm_with_tool_errors_withheld() -> None:
    calls = [_call("conversation.search") for _ in range(97)] + [
        _call("conversation.get", is_error=True, error_code="404", excerpt="not found")
        for _ in range(3)
    ]
    rows = [{"arm": "raw_sessions", "item": "q1", "trace": calls}]
    p = _proofs(rows, ("raw_sessions",))["raw_sessions"]
    assert not p["passed"] and p["tool_error_codes"] == {"404": 3}
    assert p["detail"] == "tool errors 3.0% of calls, 2% allowed; top: 404 not found ×3"
    refused = _call(
        "memory.search", is_error=True, forced_field_refused=True, refused_fields=["rerank"]
    )
    p = _proofs([{"arm": "extracted", "item": "q1", "trace": [refused]}], ("extracted",))
    assert p["extracted"]["detail"] == "tool_errors: the server refused the forced field rerank"


def test_raw_arm_must_read_turns_on_most_items() -> None:
    rows: list[dict[str, Any]] = [
        {"arm": "raw_sessions", "item": "q1", "trace": [_call("conversation.search")]},
        {"arm": "raw_sessions", "item": "q2", "trace": []},
    ]
    p = _proofs(rows, ("raw_sessions",))["raw_sessions"]
    assert p["detail"] == "conversation op on 50% of items, 95% needed"
    assert p["used"] == "conversation op 1/2, memory ops 0"


def _state() -> ItemState:
    return ItemState(
        key_to_sessions={"fact-1": {"s1"}, "fact-9": {"s9"}},
        ref_to_dataset={"session:s1#1": "s1:0", "session:s2#1": "s2:0"},
        session_of={"s1:0": "s1", "s2:0": "s2"},
        turn_chars={"s1:0": 3000, "s2:0": 10},
    )


_Q = Question("q1", "?", "", "", "multi-session", frozenset({"s1"}), frozenset({"s1:0"}), False, {})


def _entry(**kw: Any) -> dict[str, Any]:
    return {"op": "memory.search", "refs": [], "memory_keys": [], "chunk_sessions": [], **kw}


def test_decomposition_fields() -> None:
    trace = [
        _entry(
            op="conversation.search",
            refs=["session:s2#1", "session:s1#1"],
            matches={"session:s1#1": "lexical"},
        )
    ]
    d = raw_sessions.decompose(_state(), _Q, "raw_sessions", trace)
    assert d == {
        "evidence_touched": True,
        "evidence_by_kind": "",
        "first_search_gold": True,
        "first_search_gold_match": "lexical",
        "survived_construction": True,
        "gold_truncated": True,
        "turn_reached": True,
    }
    state = _state()
    state.not_stored.add("s1:0")
    assert (
        raw_sessions.decompose(state, _Q, "raw_sessions", trace)["survived_construction"] is False
    )
    assert raw_sessions.decompose(state, _Q, "both", trace)["survived_construction"] is True


def test_long_gold_turn_marked_truncated() -> None:
    state = _state()
    assert raw_sessions.decompose(state, _Q, "raw_sessions", [])["gold_truncated"] is True
    state.turn_chars["s1:0"] = raw_sessions.EMBEDDED_EXCERPT_CHARS
    assert raw_sessions.decompose(state, _Q, "raw_sessions", [])["gold_truncated"] is False


@pytest.mark.parametrize(
    ("keys", "kind"),
    [(["fact-1"], "fact"), (["summary:s1"], "chunk_or_summary_only"), (["fact-9"], "none")],
)
def test_hit_kind_split(keys: list[str], kind: str) -> None:
    trace = [_entry(memory_keys=keys)]
    assert raw_sessions.decompose(_state(), _Q, "extracted", trace)["evidence_by_kind"] == kind


@pytest.mark.parametrize(
    ("hit", "gold"),
    [
        ({"memory_keys": ["fact-1"]}, True),
        ({"chunk_sessions": ["s1"]}, True),
        ({"memory_keys": ["fact-9"]}, False),
    ],
)
def test_shipped_first_search_is_loom_search(hit: dict[str, Any], gold: bool) -> None:
    """`loom_search` is search.query: a shipped loop's first search is read from it."""
    trace = [_entry(op="search.query", matches={}, **hit)]
    d = raw_sessions.decompose(_state(), _Q, "shipped", trace)
    assert d["first_search_gold"] is gold and d["first_search_gold_match"] == ""


# ------------------------------------------------------------------ gates and analysis


def _row(item: str, arm: str, label: str, **kw: Any) -> dict[str, Any]:
    op = "memory.search" if arm == "extracted" else "conversation.search"
    call = {"op": op, "is_error": False, "ingest_inflight": 0, "latency_ms": 5}
    return {
        "item": item,
        "question": item,
        "qtype": "multi-session",
        "abstention": False,
        "arm": arm,
        "repeat": 0,
        "label": label,
        "answer": f"{arm} on {item}",
        "trace": [call],
        "wall_s": 1.0,
        "store_changed": False,
        **kw,
    }


def _plan_for(
    arms: tuple[str, ...], items: list[str], aa: list[str] | None = None
) -> dict[str, Any]:
    return {
        "arms": dict.fromkeys(arms),
        "items": items,
        "questions": {i: [i] for i in items},
        "aa_items": aa or [],
        "gate": {"kind": "majority", "margin_pp": -3.0, "repeats": 1, "few_clusters": 0},
        "latency_tail_items": items[-1:],
        "expectations": {},
        "model": MODEL,
    }


def _item_record(item: str) -> dict[str, Any]:
    side = {"tokens": 0, "embed_tokens": 0, "cost_usd": 0.0}
    return {
        "item": item,
        "broken": "",
        "construction": {"complete": True, "raw": side, "extracted": side, "query": {}},
        "server_models_on_reads": {},
        "ingest": {"tokens_in": 0, "tokens_out": 0, "cached_tokens_in": 0},
    }


def _analyse(
    rows: list[dict[str, Any]],
    plan: dict[str, Any],
    items: list[dict[str, Any]] | None = None,
    **kw: Any,
) -> dict[str, Any]:
    filled = [
        {
            "calls": 0,
            "turns": 1,
            "in_tok": 0,
            "cache_read": 0,
            "out_tok": 0,
            "modelled_usd": 0.0,
            "observed_usd": 0.0,
            "evidence_by_kind": "",
            "first_search_gold_match": "",
            "survived_construction": None,
            "gold_truncated": False,
            "evidence_touched": None,
            "first_search_gold": None,
            **r,
        }
        for r in rows
    ]
    items = items or [_item_record(i) for i in plan["items"]]
    kw.setdefault("calibration", None)
    return raw_sessions.analyse(plan, items, filled, [], **kw)


def test_band_scaled_to_gate_n() -> None:
    items = [f"q{i}" for i in range(40)]
    aa = items[:10]
    rows = []
    for n, i in enumerate(items):
        rows.append(_row(i, "extracted", "CORRECT" if n % 3 else "WRONG"))
        rows.append(_row(i, "raw_sessions", "CORRECT" if n % 4 else "WRONG"))
        rows.append(_row(i, "both", "CORRECT"))
    for n, i in enumerate(aa):
        rows.append(_row(i, "raw_sessions_aa", "CORRECT" if n % 2 else "WRONG"))
    arms = ("extracted", "raw_sessions", "both", "raw_sessions_aa")
    a = _analyse(rows, _plan_for(arms, items, aa))
    measured = max(abs(a["aa"]["lb_pp"]), abs(a["aa"]["ub_pp"]))
    assert a["band_pp"] == round(measured * math.sqrt(10 / 40), 2)
    assert a["band_note"] == f"A/A ±{measured:.1f} at n=10, scaled to n=40"


def test_lme_gate_gets_calibration() -> None:
    items = [f"q{i}" for i in range(20)]
    rows = [_row(i, arm, "CORRECT") for i in items for arm in ("extracted", "raw_sessions")]
    plan = _plan_for(("extracted", "raw_sessions"), items)
    cal = {"tpr": 0.9, "fpr": 0.1, "n_pos": 100, "n_neg": 100, "judge_model": MODEL}
    assert _analyse(rows, plan, calibration=cal)["gate"]["calibration"]["youden"] == 0.8
    assert not _analyse(rows, plan)["gate"].get("calibration")


def test_latency_frontier_reads_tail_items() -> None:
    rows = [
        _row("q1", "extracted", "CORRECT", wall_s=9.0),
        _row("q2", "extracted", "CORRECT", wall_s=2.0),
    ]
    lat = raw_sessions.latency(rows, _plan_for(("extracted",), ["q1", "q2"]))
    assert lat["tail"]["extracted"] == (2.0, 2.0) and lat["all"]["extracted"] == (2.0, 9.0)
    assert lat["tail_items"] == 1 and lat["loaded_items"] == 1


def test_latency_with_no_loaded_items_says_so() -> None:
    record = _golden_record("pilot")
    record["analysis"]["latency"]["loaded_items"] = 0
    text = raw_sessions.report(record)
    assert "\nlatency (no loaded items to compare)\n" in text
    assert "under ingest load" not in text


def test_build_cost_is_paid_once_per_namespace() -> None:
    # Two questions share each namespace: the table splits the build between them, the
    # utility and the break-even pay it once per namespace.
    items = ["q1", "q2"]
    records = []
    for i in items:
        record = _item_record(i)
        record["construction"].update(
            raw={"tokens": 0, "embed_tokens": 100, "cost_usd": 0.02},
            extracted={"tokens": 1000, "embed_tokens": 0, "cost_usd": 0.10},
        )
        records.append(record)
    rows = [
        _row(i, arm, "CORRECT", modelled_usd=0.01 if arm == "extracted" else 0.03)
        for i in items
        for arm in ("extracted", "raw_sessions")
    ]
    plan = _plan_for(("extracted", "raw_sessions"), items)
    a = _analyse(rows, plan, records, questions_per_namespace=2)
    e = a["arms"]["extracted"]
    assert (e["build_tok"], e["build_tok_ns"]) == (500, 1000)
    assert e["build_usd"] == pytest.approx(0.05) and e["build_usd_ns"] == pytest.approx(0.10)
    assert e["utility_q1"] == pytest.approx(100 / (0.10 + 0.01))
    assert e["utility_q10"] == pytest.approx(100 / (0.01 + 0.01))
    assert a["break_even"]["dollars"] == "Q = 4.0 (raw cheaper below it)"


def test_rejudge_flip_rate() -> None:
    items = ["q1", "q2"]
    rows = [
        _row("q1", "extracted", "CORRECT", rejudge_label="WRONG"),
        _row("q2", "extracted", "CORRECT", rejudge_label="CORRECT"),
        _row("q1", "raw_sessions", "CORRECT", rejudge_label="CORRECT"),
        _row("q2", "raw_sessions", "CORRECT", rejudge_label="CORRECT"),
    ]
    a = _analyse(rows, _plan_for(("extracted", "raw_sessions"), items))
    assert a["judge_flip_rate"] == 0.25


def test_blind_export_and_score(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows = [
        _row("q1", "extracted", "WRONG"),
        _row("q1", "raw_sessions", "CORRECT"),
        _row("q2", "extracted", "CORRECT"),
        _row("q2", "raw_sessions", "CORRECT"),
    ]
    q = {
        i: dataclasses.replace(_Q, qid=i, text=f"question {i}", payload={"answer": "tea"})
        for i in ("q1", "q2")
    }
    assert raw_sessions.blind_export(rows, q, tmp_path, 10, 42) == 1
    with (tmp_path / "blind_pairs.csv").open() as f:
        table = list(csv.reader(f))
    assert table[0] == ["pair_id", "question", "gold", "answer_1", "answer_2"]
    key = json.loads((tmp_path / "blind_key.json").read_text())
    assert key["p001"]["item"] == "q1"
    assert {table[1][3], table[1][4]} == {"extracted on q1", "raw_sessions on q1"}
    assert table[1][3] == f"{key['p001']['answer_1']} on q1"
    judged = {"extracted": "WRONG", "raw_sessions": "CORRECT"}
    assert key["p001"]["judge_1"] == judged[key["p001"]["answer_1"]]
    # The person marks both answers right: they agree with the judge on raw_sessions only.
    grades = tmp_path / "grades.csv"
    grades.write_text("pair_id,answer_1_correct,answer_2_correct\np001,yes,1\n")
    pairs, key_path = tmp_path / "blind_pairs.csv", tmp_path / "blind_key.json"
    assert raw_sessions.main(["blind-score", str(pairs), str(key_path), str(grades)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "blind-score: extracted: the person and the judge agree on 0 of 1 answers (0%)",
        "blind-score: raw_sessions: the person and the judge agree on 1 of 1 answers (100%)",
    ]
    grades.write_text("pair_id,answer_1_correct,answer_2_correct\np009,yes,no\n")
    assert raw_sessions.main(["blind-score", str(pairs), str(key_path), str(grades)]) == 2
    assert capsys.readouterr().out.strip() == (
        "blind-score: unreadable input (ValueError: pair p009 is not in blind_pairs.csv and "
        "blind_key.json)"
    )
    # Both marked wrong, in the other spellings: they agree with the judge on extracted only.
    grades.write_text("pair_id,answer_1_correct,answer_2_correct\np001, N ,0\n")
    assert raw_sessions.main(["blind-score", str(pairs), str(key_path), str(grades)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "blind-score: extracted: the person and the judge agree on 1 of 1 answers (100%)",
        "blind-score: raw_sessions: the person and the judge agree on 0 of 1 answers (0%)",
    ]
    # Any other cell, a blank one included, is no grade: refused, never read as "no".
    for cell in ("correct", ""):
        grades.write_text(f"pair_id,answer_1_correct,answer_2_correct\np001,{cell},yes\n")
        assert raw_sessions.main(["blind-score", str(pairs), str(key_path), str(grades)]) == 2
        assert capsys.readouterr().out.strip() == (
            f"blind-score: unreadable input (ValueError: pair p001: answer_1_correct {cell!r}; "
            "write yes/no or 1/0)"
        )


# ------------------------------------------------------------------ stage check and heartbeat


def _health(**over: Any) -> dict[str, Any]:
    return {
        "plan_sha256": "",
        "gate_withheld": "",
        "gate_verdict": "pass",
        "both_clearly_best": False,
        "proofs_failed": {},
        "broken_share": 0.0,
        "broken": {},
        "failure_limit": 0.05,
        "spend_cap_stop": "",
        "gate_items_done": 2,
        "gate_items": 2,
        "model_policy": "",
        "full_context_withheld": "",
        **over,
    }


def _record_for_check(tmp_path: Path, stage: str = "lme", **health: Any) -> dict[str, Any]:
    (tmp_path / "plan.json").write_bytes(b"{}")
    sha = hashlib.sha256(b"{}").hexdigest()
    return {
        "title": "LongMemEval-S",
        "plan": {"stage": stage, "gate": {"margin_pp": -3.0}},
        "analysis": {"gate": {"verdict": "fail", "delta_pp": -9.0, "lb_pp": -12.0, "ub_pp": -6.0}},
        "spend": {"spent_usd": 10.0, "cap_usd": 12.0},
        "full_context": {"done": 3, "rows": 5},
        "stage_health": _health(plan_sha256=sha, **health),
    }


def test_stage_check_codes(tmp_path: Path) -> None:
    record = _record_for_check(tmp_path)
    sha = record["stage_health"]["plan_sha256"][:8]
    assert stage_check(record, tmp_path) == (0, [f"stage-check: healthy (stage lme, plan {sha})"])
    record["stage_health"]["full_context_withheld"] = "spend_cap"
    assert stage_check(record, tmp_path)[1][0].endswith(
        "; note: full_context withheld by the spend cap after 3 of 5 rows"
    )
    record["stage_health"]["gate_verdict"] = "fail"
    code, lines = stage_check(record, tmp_path)
    assert code == 4 and lines[0].startswith(
        "stage-check: healthy; BEAM skipped: raw clearly worse on LongMemEval-S (ub −6.0 < −3.0 pp)"
    )


def test_stage_check_prints_each_failed_condition(tmp_path: Path) -> None:
    record = _record_for_check(
        tmp_path,
        model_policy="withheld: model_policy: …",
        proofs_failed={"extracted": "isolation: extracted called a conversation op"},
        broken_share=0.5,
        broken={"turns_not_stored": 1},
        spend_cap_stop="items",
        gate_items_done=1,
    )
    record["stage_health"]["plan_sha256"] = "f" * 64
    code, lines = stage_check(record, tmp_path)
    assert code == 3
    assert [line.split(":")[2].strip().split(" ")[0] for line in lines] == [
        "plan",
        "withheld",
        "spend",
        "proof_failed",
        "50%",
    ]


def test_pilot_record_never_skips_beam(tmp_path: Path) -> None:
    record = _record_for_check(tmp_path, stage="pilot")
    sha = record["stage_health"]["plan_sha256"][:8]
    # A failing pilot gate is a smoke reading on 30 items: it never decides BEAM.
    assert stage_check(record, tmp_path) == (
        0,
        [f"stage-check: healthy (stage pilot, plan {sha})"],
    )


def _stage_record(path: Path, data: dict[str, Any]) -> Path:
    """`data` written as a stage record, with the fields the commands read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    full = {
        "schema": raw_sessions.SCHEMA,
        "harness": "longmemeval",
        "stage_health": {},
        "failure_limit": DEFAULT_FAILURE_LIMIT,
        **data,
    }
    path.write_text(json.dumps(full))
    return path


def test_stage_check_missing_record_names_previous_stage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "run"

    def check(path: Path) -> tuple[int, str]:
        code = raw_sessions.main(["stage-check", str(path)])
        return code, capsys.readouterr().out.strip()

    pilot = out / "pilot" / "record.json"
    assert check(pilot) == (
        2,
        f"stage-check: {pilot} not found; the pilot stage has not run in this OUT: "
        f"make bench-raw-vs-extracted STAGE=pilot OUT={out}",
    )
    beam = out / "beam-500k" / "record.json"
    beam.parent.mkdir(parents=True)
    (beam.parent / "run.json").write_text("{}")
    assert check(beam) == (
        2,
        f"stage-check: {beam} not found; {beam.parent} holds an interrupted beam run; finish "
        f"it first: make bench-raw-vs-extracted STAGE=beam RESUME=1 OUT={out}",
    )
    elsewhere = tmp_path / "mine" / "record.json"
    assert check(elsewhere) == (
        2,
        f"stage-check: {elsewhere} not found; pass the record.json a finished stage wrote",
    )
    broken = out / "lme" / "record.json"
    broken.parent.mkdir()
    broken.write_text("{not json")
    code, line = check(broken)
    assert code == 2 and line.startswith(
        f"stage-check: {broken} is not a stage record (JSONDecodeError: "
    )
    broken.write_text(json.dumps({"schema": raw_sessions.SCHEMA, "title": "LongMemEval-S"}))
    assert check(broken)[1] == (
        f"stage-check: {broken} is not a stage record (ValueError: no harness, plan, analysis, "
        "stage_health, failure_limit)"
    )
    # A readable record prints stage_check's own line and exits with its code.
    record = _record_for_check(broken.parent, gate_verdict="fail")
    _stage_record(broken, record)
    code, line = check(broken)
    assert code == 4 and line.startswith("stage-check: healthy; BEAM skipped")


# ------------------------------------------------------------------ decision rows


def _lme_evidence(tmp_path: Path, **beam: Any) -> raw_sessions.Evidence:
    """The golden lme record, with the per-namespace build figures cheaper reads."""
    data = _golden_record("lme")
    data["harness"] = "longmemeval"
    arms = data["analysis"]["arms"]
    arms["extracted"].update(build_tok_ns=2480.0, build_usd_ns=0.02)
    arms["raw_sessions"].update(build_tok_ns=410.0, build_usd_ns=0.001, loop_tok=15000.0)
    data["analysis"]["shipped_minus_both"] = _gate(-1.0, -4.1, 2.1, "unresolved")
    lme = raw_sessions.StageRecord(tmp_path / "lme" / "record.json", data)
    return raw_sessions.Evidence(lme, **beam)


def _beam_record(
    folder: Path, scale: str, chat_deltas: list[float], verdict: str = ""
) -> raw_sessions.StageRecord:
    """A BEAM run's folder: three questions per chat, raw_sessions scoring the chat's delta
    above extracted (plus a small per-question spread), and the gate its rows give."""
    chats = [f"{scale}-{n}" for n in range(len(chat_deltas))]
    questions = {c: [f"{c}-q{k}" for k in range(3)] for c in chats}
    rows = []
    for chat, delta in zip(chats, chat_deltas, strict=True):
        for k, q in enumerate(questions[chat]):
            for arm, score in (("extracted", 0.5), ("raw_sessions", 0.5 + delta + 0.01 * k)):
                rows.append(
                    {"arm": arm, "question": q, "item": chat, "repeat": 0, "score": score}
                    | {"qtype": "knowledge_update", "label": None}
                )
    items = [{"item": c, "broken": ""} for c in chats]
    margin = -5.0 if scale == "500K" else None
    plan = {
        "stage": "beam",
        "scale": scale,
        "items": chats,
        "questions": questions,
        "gate": {"kind": "score", "margin_pp": margin, "repeats": 1},
        "decision_rules_sha256": raw_sessions.decision_rules_sha256(),
    }
    folder.mkdir(parents=True)
    raw_sessions.append_jsonl(folder / "rows.jsonl", rows)
    raw_sessions.append_jsonl(folder / "items.jsonl", items)
    item_of, broken = raw_sessions.broken_questions(plan, items)
    gate = paired_score_gate(
        raw_sessions.outcomes(rows, "extracted", "score"),
        raw_sessions.outcomes(rows, "raw_sessions", "score"),
        expected=list(item_of),
        clusters=item_of,
        min_delta_pp=margin or 0.0,
    ).as_dict()
    if verdict:
        gate["verdict"] = verdict
    data = {"harness": "beam", "title": f"BEAM {scale}", "plan": plan, "analysis": {"gate": gate}}
    data["failure_limit"] = DEFAULT_FAILURE_LIMIT
    return raw_sessions.StageRecord(_stage_record(folder / "record.json", data), data)


def test_decide_prints_matching_rows(tmp_path: Path) -> None:
    beam = _beam_record(tmp_path / "beam-500k", "500K", [0.01, -0.02, 0.0, 0.01], "pass")
    lines = raw_sessions.decide(_lme_evidence(tmp_path, beam_500k=beam))
    _, lb, ub = raw_sessions.interval(beam.analysis["gate"])
    row = raw_sessions.DECISION_RULES[0]
    assert lines[:5] == [
        f"decision row: Raw is as good and cheaper ({raw_sessions.METHODOLOGY})",
        "  condition: LongMemEval-S [lb −1.2, ub +4.4] vs −3.0 pp: pass | BEAM 500K "
        f"[lb {raw_sessions.pp(lb)}, ub {raw_sessions.pp(ub)}] vs −5.0 pp: pass | raw cheaper "
        "at Q ≤ 10 (tokens 15,410 vs 20,950, modelled $0.062 vs $0.081 at Q=1; tokens 15,041 "
        "vs 18,718, modelled $0.061 vs $0.063 at Q=10) | shipped − both lb −4.1 ≥ −5.0 pp",
        f"  what changes: {row.changes}",
        "  evidence by kind (extracted): fact 61%, chunk_or_summary_only 27%, none 12%",
        f"  surface measured: Claude Code {claude_code()['claude_code_version']}; Codex not "
        "measured",
    ]
    assert lines[5] == "not decidable: Gap widens with scale (needs --beam-100k <record>)"
    assert "not matched: Both clearly best (both − raw_sessions lb −1.4 ≤ 0)" in lines
    assert (
        "not decidable: Listing wins (needs --op-planning <result> --op-planning-listed <result>)"
    ) not in lines  # the listing interval already fails, so the row is decided
    assert "not matched: Listing wins (shipped_listed − shipped lb −3.0 ≤ A/A band ±3.1)" in lines
    # Without the BEAM record the row cannot be decided, and the line names the flag.
    lines = raw_sessions.decide(_lme_evidence(tmp_path))
    assert "not decidable: Raw is as good and cheaper (needs --beam-500k <record>)" in lines


def test_decide_cheaper_reads_tokens(tmp_path: Path) -> None:
    beam = _beam_record(tmp_path / "beam-500k", "500K", [0.01, -0.02, 0.0, 0.01], "pass")
    evidence = _lme_evidence(tmp_path, beam_500k=beam)
    # Cheaper in modelled dollars at every Q, but not in tokens at Q=10: not cheaper.
    evidence.lme.analysis["arms"]["raw_sessions"]["loop_tok"] = 19000.0
    lines = raw_sessions.decide(evidence)
    assert (
        "not matched: Raw is as good and cheaper (raw not cheaper at Q ≤ 10 (tokens 19,410 vs "
        "20,950, modelled $0.062 vs $0.081 at Q=1; tokens 19,041 vs 18,718, modelled $0.061 vs "
        "$0.063 at Q=10))"
    ) in lines
    assert lines[0] == (
        f"decision row: Raw is as good but dearer or slower ({raw_sessions.METHODOLOGY})"
    )
    assert "surface measured" not in lines[3]  # this row moves no default


def test_decide_raw_clearly_worse_names_routing_candidates(tmp_path: Path) -> None:
    data = _golden_record("lme")
    data["analysis"]["gate"] = _gate(-9.0, -12.0, -6.0, "fail")
    ids = [f"q{n}" for n in range(8)]
    rows = []
    for n, q in enumerate(ids):
        wins = n < 4  # raw_sessions answers the assistant questions the extracted arm misses
        qtype = "single-session-assistant" if wins else "knowledge-update"
        rows += [
            _row(q, "extracted", "WRONG" if wins else "CORRECT", qtype=qtype),
            _row(q, "raw_sessions", "CORRECT" if wins else "WRONG", qtype=qtype),
        ]
    data["plan"].update(items=ids, questions={q: [q] for q in ids})
    folder = tmp_path / "lme"
    folder.mkdir()
    raw_sessions.append_jsonl(folder / "rows.jsonl", rows)
    raw_sessions.append_jsonl(folder / "items.jsonl", [{"item": q, "broken": ""} for q in ids])
    data["failure_limit"] = DEFAULT_FAILURE_LIMIT
    lme = raw_sessions.StageRecord(folder / "record.json", data)
    lines = raw_sessions.decide(raw_sessions.Evidence(lme))
    assert lines[:2] == [
        f"decision row: Raw clearly worse ({raw_sessions.METHODOLOGY})",
        "  condition: LongMemEval-S [lb −12.0, ub −6.0] vs −3.0 pp: fail | per-type routing "
        "candidates (raw − extracted lb > 0): single-session-assistant (lb +100.0 pp)",
    ]
    assert "  evidence by kind" not in "\n".join(lines)  # that line follows row 1 only
    # The record away from its folder: its rows are missing, its gate was not withheld.
    moved = raw_sessions.StageRecord(tmp_path / "copy" / "record.json", data)
    assert raw_sessions.decide(raw_sessions.Evidence(moved))[1].endswith(
        f"per-type routing candidates: not read (no rows.jsonl beside {moved.path}; pass the "
        "record in the folder its run wrote)"
    )


def test_decide_scale_gap_reads_both_beam_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = _beam_record(tmp_path / "beam-500k", "500K", [-0.1, -0.12, -0.08, -0.11, -0.09])
    small = _beam_record(tmp_path / "beam-100k", "100K", [0.05, 0.04, 0.06, 0.05])
    drawn: list[tuple[set[str], set[str]]] = []
    original = raw_sessions.two_sample_cluster_bootstrap

    def spy(d_a: Any, c_a: Any, d_b: Any, c_b: Any, **kw: Any) -> Any:
        drawn.append((set(c_a), set(c_b)))
        return original(d_a, c_a, d_b, c_b, **kw)

    monkeypatch.setattr(raw_sessions, "two_sample_cluster_bootstrap", spy)
    g = raw_sessions.scale_gap(big, small)
    # Each scale's Δ is its own gate's; chats are drawn within each scale, never pooled.
    assert g.delta_500k == pytest.approx(big.analysis["gate"]["delta_pp"])
    assert g.delta_100k == pytest.approx(small.analysis["gate"]["delta_pp"])
    assert g.gap == pytest.approx(g.delta_500k - g.delta_100k)
    assert drawn == [(set(big.data["plan"]["items"]), set(small.data["plan"]["items"]))]
    assert (g.chats_500k, g.chats_100k) == (5, 4) and g.ub < 0 and g.t_ub < 0
    lines = raw_sessions.decide(_lme_evidence(tmp_path, beam_500k=big, beam_100k=small))
    at = lines.index(f"decision row: Gap widens with scale ({raw_sessions.METHODOLOGY})")
    assert lines[at + 1] == (
        f"  condition: Δ(500K) {raw_sessions.pp(g.delta_500k)} pp − Δ(100K) "
        f"{raw_sessions.pp(g.delta_100k)} pp = {raw_sessions.pp(g.gap)} pp [lb "
        f"{raw_sessions.pp(g.lb)}, ub {raw_sessions.pp(g.ub)}] (chats resampled within each "
        f"scale, B=10,000) | Welch t({g.df}) [{raw_sessions.pp(g.t_lb)}, "
        f"{raw_sessions.pp(g.t_ub)}] (5 and 4 chats)"
    )
    # The same small effect at both scales: the gap's interval holds 0, so no match.
    level = _beam_record(tmp_path / "beam-100k.1", "100K", [-0.1, -0.12, -0.08, -0.11])
    lines = raw_sessions.decide(_lme_evidence(tmp_path, beam_500k=big, beam_100k=level))
    assert any(
        line.startswith("not matched: Gap widens with scale (Δ(500K) − Δ(100K) = ")
        for line in lines
    )
    # A withheld gate names its reason instead.
    level.analysis["gate"].update(verdict="withheld", reason="spend_cap")
    lines = raw_sessions.decide(_lme_evidence(tmp_path, beam_500k=big, beam_100k=level))
    assert (
        "not decidable: Gap widens with scale (the BEAM 100K record's gate was withheld: spend_cap)"
    ) in lines


def test_decide_refuses_record_of_wrong_slot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pilot = _stage_record(tmp_path / "pilot" / "record.json", _golden_record("pilot"))
    lme = _stage_record(tmp_path / "lme" / "record.json", _lme_evidence(tmp_path).lme.data)
    small = _beam_record(tmp_path / "beam-100k", "100K", [0.05, 0.04]).path
    missing = tmp_path / "nope.json"
    code = raw_sessions.main(
        ["decide", str(pilot), "--beam-500k", str(small), "--beam-100k", str(missing)]
    )
    lines = capsys.readouterr().out.splitlines()
    assert code == 2
    assert lines[:2] == [
        f"decide: {pilot} is a LongMemEval-S pilot record; LME_RECORD takes the lme stage's record",
        f"decide: {small} is a BEAM 100K record; pass it as --beam-100k",
    ]
    assert lines[2].startswith(f"decide: {missing} is not a stage record (FileNotFoundError: ")
    assert raw_sessions.main(["decide", str(lme), "--beam-500k", str(lme)]) == 2
    assert capsys.readouterr().out.strip() == (
        f"decide: {lme} is a LongMemEval-S lme record; --beam-500k takes the BEAM 500K run's record"
    )
    plain = tmp_path / "plain.json"
    run = {"toolset": "coding", "profile": "plugin", "with_tools": [], "scored": []}
    plain.write_text(json.dumps(run))
    assert raw_sessions.main(["decide", str(lme), "--op-planning-listed", str(plain)]) == 2
    assert capsys.readouterr().out.strip() == (
        "decide: --op-planning and --op-planning-listed go together"
    )
    assert (
        raw_sessions.main(
            ["decide", str(lme), "--op-planning", str(plain), "--op-planning-listed", str(plain)]
        )
        == 2
    )
    assert capsys.readouterr().out.strip() == (
        f"decide: {plain} is not a result of op_planning.py plan --toolset coding --profile "
        "plugin --with-tool conversation.search; --op-planning-listed takes that run's --out file"
    )
    # Another toolset is not the run "Listing wins" reads.
    listed = tmp_path / "listed.json"
    listed.write_text(json.dumps({**run, "with_tools": ["conversation.search"]}))
    plain.write_text(json.dumps({**run, "toolset": "all"}))
    pair = ["--op-planning", str(plain), "--op-planning-listed", str(listed)]
    assert raw_sessions.main(["decide", str(lme), *pair]) == 2
    assert capsys.readouterr().out.startswith(f"decide: {plain} is not a result of ")
    # The two results must be one paired run, apart from the listed tool.
    plain.write_text(json.dumps({**run, "model": "a", "max_steps": 4, "task_ids": ["t1"]}))
    listed_run = {**run, "with_tools": ["conversation.search"], "model": "b", "max_steps": 4}
    listed.write_text(json.dumps({**listed_run, "task_ids": ["t2"]}))
    assert raw_sessions.main(["decide", str(lme), *pair]) == 2
    assert capsys.readouterr().out.strip() == (
        "decide: --op-planning and --op-planning-listed come from different runs (model a vs "
        "b; task_ids differ)"
    )
    assert raw_sessions.main(["decide", str(lme)]) == 0
    assert "not decidable: Gap widens with scale" in capsys.readouterr().out


def test_decide_listing_reads_op_planning_on_existing_tasks(tmp_path: Path) -> None:
    evidence = _lme_evidence(tmp_path)
    evidence.lme.analysis["listing"]["gate"] = _gate(6.0, 4.0, 8.0)

    def result(existing: float, history: float, listed: bool) -> dict[str, Any]:
        rows = [{"id": f"t{n}", "tool_acc": existing} for n in range(3)]
        rows += [{"id": "history-why-01", "tool_acc": history}]
        return {"scored": rows, "with_tools": ["conversation.search"] if listed else []}

    found = dataclasses.replace(
        evidence, op_planning=(result(0.9, 0.5, False), result(0.9, 1.0, True))
    )
    lines = raw_sessions.decide(found)
    at = lines.index(f"decision row: Listing wins ({raw_sessions.METHODOLOGY})")
    assert lines[at + 1] == (
        "  condition: shipped_listed − shipped lb +4.0 > A/A band ±3.1 | op-planning tool "
        "accuracy on 3 existing tasks 0.900 → 0.900 (history tasks 0.500 → 1.000)"
    )
    # A loss on the existing tasks is a regression the listing causes: no match.
    lost = dataclasses.replace(
        evidence, op_planning=(result(0.9, 0.5, False), result(0.8, 1.0, True))
    )
    assert (
        "not matched: Listing wins (op-planning tool accuracy on 3 existing tasks 0.900 → 0.800 "
        "(history tasks 0.500 → 1.000))"
    ) in raw_sessions.decide(lost)


def test_decide_unresolved_reads_lme_then_beam(tmp_path: Path) -> None:
    row = f"decision row: Unresolved ({raw_sessions.METHODOLOGY})"
    # An unresolved LongMemEval-S gate decides the row without BEAM.
    evidence = _lme_evidence(tmp_path)
    evidence.lme.analysis["gate"] = _gate(0.5, -4.0, 5.0, "unresolved")
    lines = raw_sessions.decide(evidence)
    assert lines[lines.index(row) + 1] == (
        "  condition: LongMemEval-S [lb −4.0, ub +5.0] vs −3.0 pp: unresolved"
    )
    # A resolved one leaves the row to the BEAM 500K gate, which must be given.
    assert "not decidable: Unresolved (needs --beam-500k <record>)" in raw_sessions.decide(
        _lme_evidence(tmp_path)
    )
    beam = _beam_record(tmp_path / "beam-500k", "500K", [0.01, -0.02, 0.0, 0.01], "unresolved")
    _, lb, ub = raw_sessions.interval(beam.analysis["gate"])
    lines = raw_sessions.decide(_lme_evidence(tmp_path, beam_500k=beam))
    assert lines[lines.index(row) + 1] == (
        "  condition: LongMemEval-S [lb −1.2, ub +4.4] vs −3.0 pp: pass | BEAM 500K "
        f"[lb {raw_sessions.pp(lb)}, ub {raw_sessions.pp(ub)}] vs −5.0 pp: unresolved"
    )
    beam.analysis["gate"]["verdict"] = "pass"
    lines = raw_sessions.decide(_lme_evidence(tmp_path, beam_500k=beam))
    assert any(line.startswith("not matched: Unresolved (LongMemEval-S [lb") for line in lines)


def test_decide_after_beam_skipped_names_no_beam_record(tmp_path: Path) -> None:
    # stage-check skips BEAM on this record, so no row may ask for a BEAM record.
    evidence = _lme_evidence(tmp_path)
    evidence.lme.analysis["gate"] = _gate(-9.0, -12.0, -6.0, "fail")
    lines = raw_sessions.decide(evidence)
    assert (
        "not matched: Unresolved (LongMemEval-S [lb −12.0, ub −6.0] vs −3.0 pp: fail; BEAM skipped)"
    ) in lines
    assert "not matched: Gap widens with scale (BEAM skipped)" in lines
    assert not any("--beam" in line for line in lines)
    # Both clearly best: BEAM ran, so its record is needed.
    evidence.lme.analysis["both_clearly_best"] = True
    assert "not decidable: Unresolved (needs --beam-500k <record>)" in raw_sessions.decide(evidence)


def test_decide_surface_loses_value(tmp_path: Path) -> None:
    evidence = _lme_evidence(tmp_path)
    evidence.lme.analysis["shipped_minus_both"] = _gate(-9.0, -12.0, -6.0, "fail")
    lines = raw_sessions.decide(evidence)
    at = lines.index(f"decision row: Surface loses the value ({raw_sessions.METHODOLOGY})")
    assert lines[at + 1] == "  condition: shipped − both ub −6.0 < −5.0 pp"
    assert "surface measured" not in lines[at + 3]  # this row moves no default
    # An upper bound at the margin is not below it.
    evidence.lme.analysis["shipped_minus_both"] = _gate(-8.0, -11.0, -5.0, "fail")
    assert (
        "not matched: Surface loses the value (shipped − both ub −5.0 ≥ −5.0 pp)"
        in raw_sessions.decide(evidence)
    )


def test_decide_raw_slower_on_tail(tmp_path: Path) -> None:
    beam = _beam_record(tmp_path / "beam-500k", "500K", [0.01, -0.02, 0.0, 0.01], "pass")
    evidence = _lme_evidence(tmp_path, beam_500k=beam)
    name = "Raw is as good but dearer or slower"
    row = f"decision row: {name} ({raw_sessions.METHODOLOGY})"
    raw = evidence.lme.analysis["arms"]["raw_sessions"]
    # Raw is cheaper here (test_decide_prints_matching_rows); a p95 above 2× is slower.
    raw["p95s"] = 30.0
    lines = raw_sessions.decide(evidence)
    condition = lines[lines.index(row) + 1]
    assert "| raw cheaper at Q ≤ 10 (" in condition
    assert condition.endswith("| p95 30.0 s vs 14.2 s (more than 2× extracted)")
    # Exactly 2× is not slower, so a cheaper raw arm does not match.
    raw["p95s"] = 28.4
    lines = raw_sessions.decide(evidence)
    assert any(
        line.startswith(f"not matched: {name} (raw cheaper at Q ≤ 10 (")
        and line.endswith("| p95 28.4 s vs 14.2 s (not more than 2× extracted))")
        for line in lines
    )
    raw["p95s"] = None
    assert (
        f"not decidable: {name} (the LongMemEval-S record has no p95 question time)"
        in raw_sessions.decide(evidence)
    )


def test_decide_refuses_record_planned_under_other_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _lme_evidence(tmp_path).lme.data
    data["plan"].update(decision_rules_sha256="a" * 64, git_commit="c0ffee" + "0" * 34)
    lme = _stage_record(tmp_path / "lme" / "record.json", data)
    assert raw_sessions.main(["decide", str(lme)]) == 2
    current = raw_sessions.decision_rules_sha256()
    assert capsys.readouterr().out.strip() == (
        f"decide: {lme} was planned under other decision rows (sha256 aaaaaaaaaaaa, this "
        f"checkout {current[:12]}); decide at the commit its plan names (c0ffee000000)"
    )


def _methodology_tables() -> list[list[list[str]]]:
    """The tables under methodology.md's decision rows heading, each as its body rows."""
    text = (raw_sessions.REPO_ROOT / "docs" / "benchmarks" / "methodology.md").read_text()
    section = text.split("## Raw sessions vs extracted memory: decision rows", 1)[1]
    section = section.split("\n## ", 1)[0]
    tables: list[list[list[str]]] = []
    previous = ""
    for line in section.splitlines():
        if line.startswith("|") and not previous.startswith("|"):
            tables.append([])  # a header row starts a table
        elif line.startswith("|") and not set(line) <= set("|- "):
            tables[-1].append([cell.strip() for cell in line.strip("|").split(" | ")])
        previous = line
    return tables


def test_decision_rows_match_methodology() -> None:
    from examples.software_factory.harbor import corrections_report

    qa, corrections = _methodology_tables()
    assert qa == [[r.name, r.condition, r.changes] for r in raw_sessions.DECISION_RULES]
    # The thresholds the conditions compare against are the ones the rows state.
    rules = {r.name: r.condition for r in raw_sessions.DECISION_RULES}
    margin = f"{raw_sessions.SHIPPED_MARGIN_PP:.0f} pp".replace("-", "−")
    assert rules["Raw is as good and cheaper"].endswith(f"at or above {margin}")
    assert rules["Surface loses the value"].endswith(f"below {margin}")
    assert f"every Q ≤ {raw_sessions.CHEAPER_UP_TO_Q}," in rules["Raw is as good and cheaper"]
    assert raw_sessions.SLOWER_P95 == 2.0
    assert "more than twice extracted's" in rules["Raw is as good but dearer or slower"]
    assert [(name, changes) for name, _, changes in corrections] == [
        (name, changes) for name, (changes, _) in corrections_report.DECISION_ROWS.items()
    ]
    assert corrections_report.METHODOLOGY == raw_sessions.METHODOLOGY


def test_plan_pins_decision_rules(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_path = _plan(tmp_path, FakeAdapter(FakeWorld()), [make_item("q1"), make_item("q2")])
    plan = json.loads(plan_path.read_text())
    assert plan["decision_rules_sha256"] == raw_sessions.decision_rules_sha256()
    # The hash covers the thresholds the conditions compare against, not only the text.
    monkeypatch.setattr(raw_sessions, "SHIPPED_MARGIN_PP", -6.0)
    assert plan["decision_rules_sha256"] != raw_sessions.decision_rules_sha256()


def test_heartbeat_reports_ingest_progress() -> None:
    p = Progress(items_total=5, ingesting=2, sessions_total=10, sessions_extracted=3)
    ledger = SpendLedger(100.0, 12.5)
    ledger.reserve("q1", 2.0)
    assert raw_sessions.heartbeat_line(p, ledger, 3600.0, 0.0) == (
        "ingest: 2 items in flight, 3/10 sessions extracted, imports 0/s | items done 0/5 | "
        "$12.50 spent, $2 reserved of $100"
    )
    p.ingesting, p.items_done, p.loops_total, p.loops_done = 0, 4, 30, 24
    assert raw_sessions.heartbeat_line(p, ledger, 3600.0, 0.0).endswith("| eta 12m")


# ------------------------------------------------------------------ the run folder and resume


def _kill_on(world: FakeWorld, op: str, nth: int) -> None:
    """Kill the stage at the `nth` call of `op` to an item namespace."""
    seen = [0]

    def kill(body: dict[str, Any]) -> httpx.Response | None:
        seen[0] += 1
        if seen[0] == nth:
            raise Killed
        return None

    world.overrides[op] = _on_items(kill)


def _resume_args(tmp_path: Path, **over: Any) -> argparse.Namespace:
    return _args(tmp_path, resume=str(tmp_path / "out"), out_given=False, **over)


def _killed_stage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], world: FakeWorld, **paid: Any
) -> tuple[FakeAdapter, list[DatasetItem], Path]:
    adapter = FakeAdapter(world)
    items = [make_item("q1"), make_item("q2")]
    plan_path = _plan(tmp_path, adapter, items)
    with pytest.raises(Killed):
        _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path), **paid))
    capsys.readouterr()
    world.overrides.clear()
    return adapter, items, plan_path


def test_resume_skips_completed_items(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 2)  # the second item, after the first finished
    adapter, items, plan_path = _killed_stage(tmp_path, capsys, world)
    out = tmp_path / "out"
    first = raw_sessions.read_jsonl(out / "items.jsonl")
    assert [i["item"] for i in first] == json.loads(plan_path.read_text())["items"][:1]
    before = len(_item_namespaces(world))
    assert _paid(world, adapter, items, _resume_args(tmp_path)) == 0
    assert len(_item_namespaces(world)) == before + 1  # only the unfinished item runs again
    done = raw_sessions.read_jsonl(out / "items.jsonl")
    assert [i["item"] for i in done] == json.loads(plan_path.read_text())["items"]
    assert "(1 item); it runs again" in capsys.readouterr().out


def test_resume_counts_interrupted_work(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 2)  # both items in flight
    adapter, items, plan_path = _killed_stage(tmp_path, capsys, world, concurrency=2)
    out = tmp_path / "out"
    plan = json.loads(plan_path.read_text())
    dead = _item_namespaces(world)
    calibrations = sum(op == "calibrate" for op, _ in world.log)
    assert raw_sessions.read_jsonl(out / "items.jsonl") == [] and calibrations == 1
    code = _paid(world, adapter, items, _resume_args(tmp_path))
    printed = capsys.readouterr().out
    assert code == 0, printed
    reserved = sum(plan["item_high_usd"].values())
    assert sum(op == "calibrate" for op, _ in world.log) == 1  # calibration.json reused
    line = next(x for x in printed.splitlines() if x.startswith("resume: counted"))
    assert line.startswith(
        f"resume: counted {raw_sessions.usd(reserved)} at reserved high figures for work the "
        "interruption cut short (2 items); it runs again, the items in new namespaces | "
    )
    assert "left of" in line and "for 2 items still to run (high estimate" in line
    assert set(dead) <= set(world.erased)
    record = json.loads((out / "record.json").read_text())
    assert record["spend"]["interrupted_usd"] == pytest.approx(reserved, abs=1e-4)
    assert record["spend"]["own_usd"] >= record["spend"]["interrupted_usd"]
    assert record["resumed"][0]["items_rerun"] == 2
    assert printed.index("resume: counted") < printed.index("stage lme:")


def test_resume_counts_a_calibration_cut_short(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    adapter = FakeAdapter(world)
    items = [make_item("q1"), make_item("q2")]
    plan_path = _plan(tmp_path, adapter, items)

    async def killed(*a: Any, **k: Any) -> Any:
        raise Killed

    adapter.calibrate = killed  # type: ignore[method-assign]
    with pytest.raises(Killed):  # a cap with room to run the calibration twice
        _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path), max_spend_usd=10.0))
    capsys.readouterr()
    adapter = FakeAdapter(world)
    assert _paid(world, adapter, items, _resume_args(tmp_path)) == 0
    printed = capsys.readouterr().out
    assert "resume: counted $2 at reserved high figures for work the interruption cut short " in (
        printed
    )
    assert "(the judge calibration)" in printed
    assert sum(op == "calibrate" for op, _ in world.log) == 1  # run again after the kill


def test_resume_twice_counts_each_interruption_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 2)  # the second item, after the first finished
    adapter, items, plan_path = _killed_stage(tmp_path, capsys, world)
    plan = json.loads(plan_path.read_text())
    second = plan["items"][1]
    _kill_on(world, "conversation.set_logging", 1)  # the resumed second item dies again
    with pytest.raises(Killed):
        _paid(world, adapter, items, _resume_args(tmp_path))
    world.overrides.clear()
    assert _paid(world, adapter, items, _resume_args(tmp_path)) == 0
    record = json.loads((tmp_path / "out" / "record.json").read_text())
    assert [r["items_rerun"] for r in record["resumed"]] == [1, 1]
    assert record["spend"]["interrupted_usd"] == pytest.approx(
        2 * plan["item_high_usd"][second], abs=1e-4
    )
    assert len(raw_sessions.read_jsonl(tmp_path / "out" / "items.jsonl")) == 2


def test_resume_reruns_an_item_whose_done_line_was_cut(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 2)  # the second item, after the first finished
    adapter, items, plan_path = _killed_stage(tmp_path, capsys, world)
    out = tmp_path / "out"
    done = out / "items.jsonl"
    done.write_bytes(done.read_bytes()[:-10])  # a kill in the middle of the append
    assert raw_sessions.read_jsonl(done) == []
    assert len(raw_sessions.read_jsonl(out / "rows.jsonl")) == 3  # its rows went first
    assert _paid(world, adapter, items, _resume_args(tmp_path)) == 0
    plan = json.loads(plan_path.read_text())
    assert sorted(i["item"] for i in raw_sessions.read_jsonl(done)) == sorted(plan["items"])
    rows = raw_sessions.read_jsonl(out / "rows.jsonl")
    assert sorted((r["item"], r["arm"]) for r in rows) == sorted(
        (i, a) for i in plan["items"] for a in raw_sessions.arms_of(plan)
    )


def test_resume_erases_a_killed_runs_items(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.asynccontextmanager
    async def no_exit_block(*a: Any, **k: Any) -> Any:
        yield

    monkeypatch.setattr(raw_sessions, "erase_on_exit", no_exit_block)  # a hard kill skips it
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 1)
    adapter, items, _ = _killed_stage(tmp_path, capsys, world)
    probe = next(b["namespace"] for b in world.ops("namespace.register"))
    killed = _item_namespaces(world)
    assert world.erased == [probe]  # the probe is erased in preflight, the item is not
    monkeypatch.setattr(raw_sessions, "erase_on_exit", bench_namespaces.erase_on_exit)
    assert _paid(world, adapter, items, _resume_args(tmp_path)) == 0
    assert set(killed) <= set(world.erased)
    journal = raw_sessions.read_jsonl(tmp_path / "out" / "spend.jsonl")
    assert {line["op"] for line in journal} == {"reserve", "settle"}


def test_resume_with_no_journal_records_the_resume(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 1)
    adapter, items, _ = _killed_stage(tmp_path, capsys, world)
    out = tmp_path / "out"
    (out / "spend.jsonl").unlink()  # killed after run.json, before the journal opened
    assert _paid(world, adapter, items, _resume_args(tmp_path)) == 0
    assert "resume: nothing was in flight at the interruption" in capsys.readouterr().out
    assert len(raw_sessions.read_jsonl(out / "resumes.jsonl")) == 1


def test_resume_keeps_cap_and_spent_before(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed = tmp_path / "earlier" / "record.json"
    seed.parent.mkdir()
    seed.write_text(json.dumps({"spend": {"own_usd": 5.0}}))
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 2)
    adapter, items, plan_path = _killed_stage(tmp_path, capsys, world, spent_before=[str(seed)])
    plan = json.loads(plan_path.read_text())
    run_json = json.loads((tmp_path / "out" / "run.json").read_text())
    assert run_json["cap_usd"] == pytest.approx(plan["max_spend_usd"] + 5.0)
    refused: list[tuple[dict[str, Any], str]] = [
        ({"max_spend_usd": 1000.0}, "a resume may lower it, not raise it"),
        ({"spent_before": [str(seed)]}, "resume: drop --spent-before"),
        ({"base_url": "http://elsewhere"}, f"pass --base-url {BASE}"),
    ]
    for over, line in refused:
        assert _paid(world, adapter, items, _resume_args(tmp_path, **over)) == 2
        assert line in capsys.readouterr().out
    lower = run_json["cap_usd"] - 0.01
    assert _paid(world, adapter, items, _resume_args(tmp_path, max_spend_usd=lower)) == 0
    record = json.loads((tmp_path / "out" / "record.json").read_text())
    assert record["cap_lowered_on_resume"] and record["cap_usd"] == pytest.approx(lower)
    assert record["spend"]["seeded_usd"] == 5.0
    assert record["spend"]["spent_usd"] == pytest.approx(5.0 + record["spend"]["own_usd"])


def test_resume_refusal_names_commits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 2)
    adapter, items, _ = _killed_stage(tmp_path, capsys, world)
    planned = json.loads((tmp_path / "out" / "run.json").read_text())["git_commit"]
    monkeypatch.setattr(raw_sessions, "git_commit", lambda: "b" * 40)
    assert _paid(world, adapter, items, _resume_args(tmp_path)) == 2
    assert (
        f"resume: {tmp_path / 'out'} was planned at {planned[:12]}, this checkout is "
        f"bbbbbbbbbbbb; check out {planned[:12]} to resume these 1 remaining items"
    ) in capsys.readouterr().out


def test_resume_without_plan_copy_refuses_with_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    out = tmp_path / "out"
    out.mkdir()
    assert _paid(world, FakeAdapter(world), [], _resume_args(tmp_path)) == 2
    assert capsys.readouterr().out.strip() == (
        f"resume: {out}/plan.json not found; resume the folder a paid run wrote (it holds "
        "run.json and spend.jsonl); if the stage never started, run it without --resume "
        "(make: without RESUME=1)"
    )


def test_fresh_run_refuses_out_with_a_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = FakeWorld()
    _kill_on(world, "conversation.set_logging", 2)
    adapter, items, plan_path = _killed_stage(tmp_path, capsys, world)
    assert _paid(world, adapter, items, _args(tmp_path, plan=str(plan_path))) == 2
    out = tmp_path / "out"
    assert capsys.readouterr().out.strip() == (
        f"out: {out} holds an interrupted run; continue it with --resume {out} (make: RESUME=1), "
        'which also erases the namespaces it left; to drop it instead, see "Running a stage '
        'again" in docs/benchmarks/running.md'
    )


def test_finished_stage_refusal_names_move_aside(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, world, out = _stage(tmp_path, capsys)
    assert code == 0
    Path(f"{out}.1").mkdir()
    adapter = FakeAdapter(world)
    items = [make_item("q1"), make_item("q2")]
    plan = str(tmp_path / "plans" / "lme.json")
    assert _paid(world, adapter, items, _args(tmp_path, plan=plan)) == 2
    assert capsys.readouterr().out.strip() == (
        f"out: {out} holds a finished stage (record.json); to run this stage again, move it "
        f"aside (mv {out} {out}.2); the plans and the other stages' folders stay where they are"
    )
    assert _paid(world, adapter, items, _resume_args(tmp_path)) == 2
    assert (
        f"resume: {out} already holds record.json; the run finished, so there is nothing to "
        f"resume; to run the stage again, move it aside (mv {out} {out}.2) and start it without "
        "--resume (make: without RESUME=1)"
    ) in capsys.readouterr().out


def test_finished_beam_500k_refusal_moves_both_folders(tmp_path: Path) -> None:
    big, small = tmp_path / "beam-500k", tmp_path / "beam-100k"
    for folder in (big, small):
        folder.mkdir()
        (folder / "run.json").write_text("{}")
        (folder / "record.json").write_text("{}")
    Path(f"{small}.1").mkdir()  # one suffix free for both paths
    plan = {"stage": "beam", "scale": "500K"}
    kept = "the plans and the other stages' folders stay where they are"
    assert raw_sessions.out_refusal(big, plan) == (
        f"out: {big} holds a finished stage (record.json); to run the BEAM stage again, move "
        f"both BEAM folders aside (mv {big} {big}.2; mv {small} {small}.2); {kept}"
    )
    # With no finished 100K run, moving beam-500k alone runs the stage again.
    (small / "record.json").unlink()
    assert raw_sessions.out_refusal(big, plan) == (
        f"out: {big} holds a finished stage (record.json); to run this stage again, move it "
        f"aside (mv {big} {big}.1); {kept}"
    )


# ------------------------------------------------------------------ operator text


def _literals(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    return [
        n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def test_operator_lines_cite_no_planning_ids() -> None:
    bench = Path(raw_sessions.__file__).resolve().parent
    pattern = re.compile(r"§|\bFR\d+\b|\bPRD\b|\.eval/|\bUX\d|design doc")
    for name in ("raw_sessions.py", "agent_arms.py"):
        hits = [s for s in _literals(bench / name) if pattern.search(s)]
        assert hits == [], name


# ------------------------------------------------------------------ the report


def _arm_stats(arm: str, acc: float, build: float, items: int = 500) -> dict[str, Any]:
    reads_memory = arm in ("extracted", "both")
    reads_turns = arm != "extracted"
    return {
        "items": items,
        "acc": acc,
        "abst": 0.8,
        "calls": 2.1,
        "turns": 3.4,
        "in_tok": 18240.0,
        "cached": 14900.0,
        "out_tok": 310.0,
        "build_tok": build,
        "p50s": 6.1,
        "p95s": 14.2,
        "incomplete_items": 0,
        "survived": 0.962,
        "gold_truncated": 0.04 if reads_turns else 0.0,
        "evidence_touched": 0.884,
        "first_search_gold": 0.71,
        "first_search_gold_match": (
            {"both": 0.37, "lexical": 0.41, "semantic": 0.22} if reads_turns else {}
        ),
        "correct_given_reached": 0.781,
        "evidence_by_kind": (
            {"fact": 0.61, "chunk_or_summary_only": 0.27, "none": 0.12} if reads_memory else {}
        ),
        "tokens_per_question": 20950.0,
        "loop_tok": 18470.0,
        "build_usd": 0.01,
        "query_usd_modelled": 0.061,
        "modelled_usd": 0.071,
        "observed_usd": 0.064,
        "utility_q1": 10.1,
        "utility_q10": 13.9,
        "server_model_on_reads": 0.03,
        "extraction_tokens": [0.0, 0.0, 0.0],
    }


def _shipped_stats(arm: str, acc: float, items: int) -> dict[str, Any]:
    stats = _arm_stats(arm, acc, 2890.0, items)
    stats["first_search_gold_match"] = {}  # an MCP result carries no match
    stats["evidence_by_kind"] = {"fact": 0.55, "chunk_or_summary_only": 0.3, "none": 0.15}
    stats["hook"] = {
        "recall_block": 0.92,
        "tokens": 2140.0,
        "p95_s": {"SessionStart": 1.8, "UserPromptSubmit": 2.6},
        "timed_out": 0,
        "previewed": 0,
    }
    stats["delivery"] = {
        "turn_reached": 0.96,
        "channels": {"hook block": 0.7, "loom_search refs": 0.58, "loom_op conversation.*": 0.04},
        "first_turn_loom_call": 0.41,
        "writes_refused": 0,
    }
    return stats


def _gate(delta: float, lb: float, ub: float, verdict: str = "pass") -> dict[str, Any]:
    return {"verdict": verdict, "delta_pp": delta, "lb_pp": lb, "ub_pp": ub}


def _golden_record(stage: str) -> dict[str, Any]:
    pilot = stage == "pilot"
    n = 30 if pilot else 500
    arms = ["extracted", "raw_sessions", "both", "shipped"]
    arms += [] if pilot else ["shipped_listed", "raw_sessions_aa"]
    proof = {
        "extracted": "memory.search 30/30, conversation ops 0",
        "raw_sessions": "conversation op 30/30, memory ops 0",
        "both": "used both 29/30",
        "shipped": "turn reached 29/30 (hook block 21/30, loom_search refs 17/30, "
        "loom_op conversation.* 2/30, none 1/30)",
        "shipped_listed": "turn reached 97/100",
        "raw_sessions_aa": "conversation op 100/100, memory ops 0",
    }
    stats = {
        "extracted": _arm_stats("extracted", 0.714, 2480.0, n),
        "raw_sessions": _arm_stats("raw_sessions", 0.73, 410.0, n),
        "both": _arm_stats("both", 0.742, 2890.0, n),
        "shipped": _shipped_stats("shipped", 0.708, n),
        "shipped_listed": _shipped_stats("shipped_listed", 0.716, 100),
        "raw_sessions_aa": _arm_stats("raw_sessions_aa", 0.726, 410.0, 100),
    }
    main = _gate(1.6, -1.2, 4.4)
    main["calibration"] = {"youden": 0.91, "delta_pp": 1.6, "lb_pp": -1.2, "ub_pp": 4.4}
    return {
        "title": "LongMemEval-S",
        "plan_sha256": "9f3c1a" + "0" * 58,
        "plan": {
            "stage": stage,
            "arms": dict.fromkeys(arms),
            "items": [f"q{i}" for i in range(n)],
            "gate": {"kind": "majority", "repeats": 3, "margin_pp": -3.0},
            "model": MODEL,
            "org": "dev",
            "full_context": not pilot,
            "decision_rules_sha256": raw_sessions.decision_rules_sha256(),
        },
        "analysis": {
            "arms": {a: stats[a] for a in arms},
            "proofs": {
                a: {"passed": True, "detail": "", "used": proof[a], "tool_error_rate": 0.004}
                for a in arms
            },
            "gate": main,
            "mean_gate": _gate(1.4, -1.1, 3.9),
            "unchanged_gate": _gate(1.7, -1.1, 4.5),
            "store_changed_share": 0.02,
            "both_minus_extracted": _gate(2.8, 0.3, 5.3),
            "both_minus_raw_sessions": _gate(1.2, -1.4, 3.8),
            "both_clearly_best": False,
            "shipped_minus_both": _gate(-3.4, -6.3, -0.5, "fail"),
            "listing": None
            if pilot
            else {
                "gate": _gate(0.8, -3.0, 4.6, "unresolved"),
                "band_pp": 3.1,
                "items": 100,
                "wrong_tool_rate": {"shipped": 0.12, "shipped_listed": 0.09},
                "calls": {"shipped": 2.4, "shipped_listed": 2.6},
                "added_tokens": [8, 210],
            },
            "aa": None if pilot else _gate(0.3, -3.1, 2.9, "unresolved"),
            "full_context": None if pilot else _gate(-7.0, -10.4, -3.6, "fail"),
            "band_pp": 4.0 if pilot else 1.4,
            "band_note": (
                "band not measured at this n" if pilot else "A/A ±3.1 at n=100, scaled to n=500"
            ),
            "loop_flip_rate": 0.068,
            "judge_flip_rate": 0.024,
            "per_type": [
                {
                    "qtype": "knowledge-update",
                    "raw_sessions": 0.705,
                    "extracted": 0.769,
                    "expected": "extracted>=raw",
                    "held": True,
                },
                {
                    "qtype": "single-session-assistant",
                    "raw_sessions": 0.911,
                    "extracted": 0.821,
                    "expected": "raw>=extracted",
                    "held": True,
                },
            ],
            "latency": {
                "tail_items": min(50, n // 2),
                "loaded_items": n - min(50, n // 2),
                "tail": {a: (6.1, 14.2) for a in arms},
                "all": {a: (6.8, 16.0) for a in arms},
                "search_modes": {"hybrid": (210.0, 520.0), "lexical": (120.0, 310.0)},
                "mean_ingest_inflight": 3.2,
            },
            "break_even": {
                "tokens": "never (raw cheaper at every Q)",
                "dollars": "never (raw cheaper at every Q)",
                "price_only": "never (raw cheaper at every Q)",
            },
        },
        "full_context": {"rows": n, "done": n, "withheld": ""},
        "full_context_stats": {"acc": 0.66, "abst": 0.7, "in_tok": 104200.0, "out_tok": 180.0},
        "spend": {
            "spent_usd": 2814.2,
            "cap_usd": 3380.0,
            "items_usd": 2690.1,
            "calibration_usd": 1.7,
            "full_context_usd": 122.4,
            "interrupted_usd": 0.0,
        },
        "cap_source_text": "plan high estimate",
        "withheld": [],
        "resumed": [],
        "ingest_totals": {
            "items": 30,
            "turns_stored": 1410,
            "logging_disabled": 0,
            "written": 20610,
            "thread_id_matches": 30,
            "imports_per_s": 158.0,
            "s_per_extraction": 12.1,
        },
        "cache_check": 1.0,
        "out": f"/tmp/loom_raw_vs_extracted/{stage}",
        "base_url": "http://localhost:7777",
        "spent_before": [],
        "transcripts": 10,
    }


def _reports() -> dict[str, str]:
    return {stage: raw_sessions.report(_golden_record(stage)) for stage in ("lme", "pilot")}


def test_report_text_matches_layout() -> None:
    assert _reports() == json.loads(GOLDEN.read_text())


def test_report_withholds_a_failed_arm_and_a_capped_reference() -> None:
    record = _golden_record("lme")
    record["analysis"]["proofs"]["both"].update(passed=False, detail="isolation: …")
    record["full_context"] = {"rows": 500, "done": 300, "withheld": "spend_cap"}
    text = raw_sessions.report(record)
    assert "both            withheld: proof_failed isolation: …" in text
    assert "both          decomposition" not in text
    assert "full_context    withheld (spend cap, 300/500 rows)" in text
    assert "full_context − raw_sessions: withheld (spend cap, 300/500 rows)" in text
    assert "withheld: full_context after 300 of 500 rows (spend cap; descriptive only)" in text


if __name__ == "__main__" and "--capture" in sys.argv:
    GOLDEN.write_text(json.dumps(_reports(), indent=1, ensure_ascii=False) + "\n")
