"""bench/longmemeval.py --answerer agent: LongMemEval's side of the agent study.

A paid stage runs end to end against `raw_sessions_fakes.FakeWorld` (the Loom server and
the Anthropic API in one MockTransport), through `main()` with a real command line.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import bench_namespaces, longmemeval, raw_sessions
from bench.agent_loop import CALIBRATION_KEY
from bench.longmemeval import LmeAdapter, _lme_item, _lme_session_write_body
from bench.raw_sessions import read_jsonl, stage_check
from server.llm import traits
from tests.unit.raw_sessions_fakes import CLAIMS, MODEL, FakeWorld, jwt

BASE = "http://loom.test"
_RUN_AGENT = longmemeval._run_agent  # before any test wraps it


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    traits.reset_for_tests()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(raw_sessions, "policy_lines", lambda model: [])
    monkeypatch.setattr(raw_sessions, "snapshot", lambda: {"llm": MODEL})
    monkeypatch.setattr(raw_sessions, "CHARGE_POLL_S", 0.001)
    monkeypatch.setattr(raw_sessions, "CHARGE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(raw_sessions, "GUARD_POLL_S", 0.001)
    monkeypatch.setattr(raw_sessions, "GUARD_TIMEOUT_S", 0.01)
    monkeypatch.setattr(bench_namespaces, "_MINTED", [])


def _lme(qid: str, *, qtype: str = "single-session-user") -> dict[str, Any]:
    """A small LongMemEval item: three haystack sessions, one of them repeated."""
    return {
        "question_id": qid,
        "question_type": qtype,
        "question": f"What do I drink in the morning ({qid})?",
        "answer": "green tea",
        "question_date": "2023/05/30 (Tue) 23:40",
        "haystack_session_ids": [f"{qid}-s1", f"{qid}-s2", f"{qid}-s1"],
        "haystack_dates": [
            "2023/05/20 (Sat) 02:21",
            "2023/05/21 (Sun) 10:00",
            "2023/05/22 (Mon) 11:00",
        ],
        "haystack_sessions": [
            [
                {"role": "user", "content": "I drink green tea every morning.", "has_answer": True},
                {"role": "assistant", "content": "Green tea is a fine start."},
            ],
            [
                {"role": "user", "content": "Plan a trip to Lisbon."},
                {"role": "assistant", "content": "Here is a plan."},
            ],
            [{"role": "user", "content": "I drink green tea every morning."}],
        ],
        "answer_session_ids": [f"{qid}-s1"],
    }


def test_reader_path_body_unchanged() -> None:
    """The reader path's body, key for key and in order, as it was built inline."""

    def inline(
        identity: dict[str, Any],
        session: list[dict[str, Any]],
        date: str,
        sid: str,
        no_instructions: bool,
        ingest_json: dict[str, Any] | None,
        instructions: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {**identity, "messages": session, "max_tokens": 4096}
        if ingest_json:
            body.update(ingest_json)
        if sid:
            body["session_id"] = sid
        if not no_instructions:
            body["extraction_instructions"] = instructions
        if date:
            body["observation_date"] = date
        return body

    identity = {"org": "dev", "namespace": "lme-1", "agent": "lme-bench", "user_id": "-"}
    session: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    jsons: tuple[dict[str, Any] | None, ...] = (None, {"detect_updates": True})
    for date in ("", "2023-05-20"):
        for sid in ("", "s1"):
            for no_instructions in (False, True):
                for ingest_json in jsons:
                    want = inline(
                        identity, session, date, sid, no_instructions, ingest_json, "be rich"
                    )
                    got = _lme_session_write_body(
                        identity,
                        session,
                        date,
                        sid,
                        instructions=None if no_instructions else "be rich",
                        ingest_json=ingest_json,
                    )
                    assert json.dumps(got) == json.dumps(want)


def test_agent_mode_sends_no_bench_instructions() -> None:
    item = _lme_item(_lme("q1"), org="dev")
    assert all("extraction_instructions" not in b for b in item.write_bodies)
    assert all(b["agent"] == "lme-bench" and b["max_tokens"] == 4096 for b in item.write_bodies)


def test_lme_item_threads_match_sessions() -> None:
    item = _lme_item(_lme("q1"), org="acme")
    assert [t.thread_id for t in item.threads] == ["q1-s1", "q1-s2"]  # the repeat kept once
    assert [b["session_id"] for b in item.write_bodies] == ["q1-s1", "q1-s2"]
    assert {b["org"] for b in item.write_bodies} == {"acme"}
    assert [t.title for t in item.threads] == ["Session 1", "Session 2"]


def test_lme_item_turn_ts_and_refs() -> None:
    item = _lme_item(_lme("q1"), org="dev")
    turns = item.threads[0].turns
    start = datetime(2023, 5, 20, 2, 21, tzinfo=UTC)
    assert [t.ts for t in turns] == [start, start + timedelta(seconds=1)]
    assert [t.dataset_ref for t in turns] == ["q1-s1:0", "q1-s1:1"]
    q = item.questions[0]
    assert q.gold_refs == {"q1-s1:0"} and q.gold_sessions == {"q1-s1"}
    assert not q.abstention and _lme_item(_lme("q1_abs"), org="dev").questions[0].abstention


def test_lme_item_date_iso() -> None:
    item = _lme_item(_lme("q1"), org="dev")
    q = item.questions[0]
    assert q.date == "2023/05/30 (Tue) 23:40" and q.date_iso == "2023-05-30"
    assert [b["observation_date"] for b in item.write_bodies] == ["2023-05-20", "2023-05-21"]


def _main(monkeypatch: pytest.MonkeyPatch, argv: list[str], world: FakeWorld | None = None) -> int:
    transport = world.transport() if world else None

    async def with_transport(args: Any) -> int:
        return await _RUN_AGENT(args, transport=transport)

    monkeypatch.setattr(longmemeval, "_run_agent", with_transport)
    monkeypatch.setattr(sys, "argv", ["longmemeval.py", *argv])
    return asyncio.run(longmemeval.main())


def _dataset(tmp_path: Path, n: int) -> Path:
    path = tmp_path / "lme.json"
    path.write_text(json.dumps([_lme(f"q{i}") for i in range(n)]))
    return path


def _dry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, data: Path, *extra: str) -> Path:
    """A plan of the isolated arms: the shipped arm runs the plugin's hooks with node,
    which test_bench_raw_sessions.py covers with the hooks stubbed."""
    plan = tmp_path / "plans" / "lme.json"
    argv = ["--answerer", "agent", "--dataset", str(data), "--dry", "--stage", "lme"]
    argv += ["--model", MODEL, "--repeats", "1", "--no-aa", "--plan-out", str(plan)]
    argv += ["--agent-arms", "extracted,raw_sessions,both", *extra]
    assert _main(monkeypatch, argv) == 0
    return plan


def test_dry_plans_every_item_unless_limited(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The reader's cost default of 50 items must not shrink a stage plan.
    data = _dataset(tmp_path, 51)
    assert len(json.loads(_dry(monkeypatch, tmp_path, data).read_text())["items"]) == 51
    limited = _dry(monkeypatch, tmp_path, data, "--limit", "3")
    assert len(json.loads(limited.read_text())["items"]) == 3


def test_limited_plan_is_a_seeded_sample(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _dataset(tmp_path, 60)
    ids = [f"q{i}" for i in range(60)]
    plans = {}
    for seed in ("1", "2"):
        plan = _dry(monkeypatch, tmp_path, data, "--limit", "30", "--seed", seed)
        plans[seed] = json.loads(plan.read_text())["items"]
        assert plans[seed] == raw_sessions.seeded_order(ids, int(seed))[:30]
    assert set(plans["1"]) != set(plans["2"])
    assert plans["1"] != ids[:30]  # not the file's first 30


def _paid_argv(data: Path, plan: Path, out: Path, *extra: str) -> list[str]:
    return [
        "--answerer",
        "agent",
        "--dataset",
        str(data),
        "--base-url",
        BASE,
        "--plan",
        str(plan),
        "--out",
        str(out),
        "--concurrency",
        "1",
        "--heartbeat",
        "0",
        *extra,
    ]


@pytest.mark.parametrize(
    ("extra", "line"),
    [
        (["--sessions-per-call", "3"], "--sessions-per-call must be 1 with --answerer agent"),
        (
            ["--model", MODEL, "--judge-model", "gpt-4.1"],
            f"flags: --judge-model gpt-4.1 differs from --model {MODEL}; drop it, one --model "
            "sets every role",
        ),
        (["--reader-model", "gpt-4.1"], "flags: --reader-model gpt-4.1 differs from the plan's"),
        (["--agent-arms", "extracted,bogus"], "--agent-arms: unknown arm bogus"),
        (["--agent-arms", "both"], "--agent-arms must include extracted and raw_sessions"),
        (["--model", "gpt-4.1"], "--model gpt-4.1: the agent loop runs on the Anthropic API"),
        ([], "a paid run needs --plan (write one with --dry --plan-out <path>) or --resume"),
    ],
)
def test_agent_flags_refused(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    extra: list[str],
    line: str,
) -> None:
    argv = ["--answerer", "agent", "--dataset", str(tmp_path / "none.json"), *extra]
    assert _main(monkeypatch, argv) == 2
    assert line in capsys.readouterr().out


def test_judge_adapter_uses_llm_judge() -> None:
    sent: list[dict[str, Any]] = []

    def api(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        usage = {"input_tokens": 300, "output_tokens": 1}
        return httpx.Response(
            200, json={"content": [{"type": "text", "text": "yes"}], "usage": usage}
        )

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
            adapter = LmeAdapter({})
            q = _lme_item(_lme("q1"), org="dev").questions[0]
            return await adapter.judge(client, q, "You drink green tea.", MODEL)

    out = asyncio.run(go())
    assert out.label == "CORRECT" and out.error == ""
    assert out.usage == {"prompt_tokens": 300, "completion_tokens": 1}
    prompt = sent[0]["messages"][0]["content"]
    assert "Answer yes or no only." in prompt and "green tea" in prompt
    assert sent[0]["model"] == MODEL


def test_full_context_runs_after_preflight_under_cap(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    data = _dataset(tmp_path, 2)
    plan = _dry(monkeypatch, tmp_path, data)
    printed = capsys.readouterr().out.splitlines()
    assert printed[-1].startswith(
        "next (paid; needs the owner's yes): PYTHONPATH=$PWD .venv/bin/python "
        f"bench/longmemeval.py --answerer agent --dataset {data} --base-url "
    )
    world = FakeWorld()
    out = tmp_path / "out"
    code = _main(monkeypatch, [*_paid_argv(data, plan, out), "--token", jwt(CLAIMS)], world)
    assert code == 0, capsys.readouterr().out
    rows = read_jsonl(out / "full_context.jsonl")
    assert sorted(r["question_id"] for r in rows) == ["q0", "q1"]
    assert all(r["judge_label"] == "CORRECT" for r in rows)
    journal = read_jsonl(out / "spend.jsonl")
    reserves = [line["key"] for line in journal if line["op"] == "reserve"]
    assert reserves[0] == CALIBRATION_KEY
    assert [k.startswith("fc:") for k in reserves] == [False, False, False, True, True]
    first_health = next(n for n, (op, _) in enumerate(world.log) if op == "health")
    readers = [
        n
        for n, (op, b) in enumerate(world.log)
        if op == "anthropic.messages" and "tools" not in b and "<history>" not in str(b)
    ]
    assert readers and min(readers) > first_health
    assert all("extraction_instructions" not in b for b in world.ops("memory.set_from_messages"))


def test_full_context_cap_stop_keeps_stage_healthy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    data = _dataset(tmp_path, 5)
    plan = _dry(monkeypatch, tmp_path, data)
    # Each reference row reserves $2, so a cap can cover the $2 calibration and every gate
    # item and still end inside the reference. A first run with room for everything gives
    # the actual spend at each step; the fake's costs are fixed, so a second run whose cap
    # leaves less than $2 after the third row repeats them and stops there.
    planned = json.loads(plan.read_text())
    planned["full_context_high_usd"] = dict.fromkeys(planned["items"], 2.0)
    plan.write_text(json.dumps(planned))
    roomy = tmp_path / "roomy"
    argv = [*_paid_argv(data, plan, roomy), "--token", jwt(CLAIMS), "--max-spend-usd", "20"]
    assert _main(monkeypatch, argv, FakeWorld()) == 0
    settles = [line for line in read_jsonl(roomy / "spend.jsonl") if line["op"] == "settle"]
    before = sum(s["usd"] for s in settles if not s["key"].startswith("fc:"))
    fc = [s["usd"] for s in settles if s["key"].startswith("fc:")]
    cap = before + sum(fc[:3]) + 2.0 - 0.0001
    capsys.readouterr()
    out = tmp_path / "out"
    argv = [*_paid_argv(data, plan, out), "--token", jwt(CLAIMS), "--max-spend-usd", f"{cap:.6f}"]
    assert _main(monkeypatch, argv, FakeWorld()) == 0
    printed = capsys.readouterr().out
    assert "full_context: withheld after 3 of 5 rows by the spend cap" in printed
    assert "full_context    withheld (spend cap, 3/5 rows)" in printed
    record = json.loads((out / "record.json").read_text())
    assert record["full_context"] == {"rows": 5, "done": 3, "withheld": "spend_cap"}
    assert record["withheld"] == [] and record["spend_cap_stop"] == ""
    code, lines = stage_check(record, out)
    assert code == 0 and lines[0].endswith(
        "; note: full_context withheld by the spend cap after 3 of 5 rows"
    )


def test_agent_org_flag_reaches_every_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    data = _dataset(tmp_path, 2)
    plan = _dry(monkeypatch, tmp_path, data, "--org", "acme", "--no-full-context")
    world = FakeWorld()
    token = jwt({**CLAIMS, "org": "acme"})
    code = _main(monkeypatch, [*_paid_argv(data, plan, tmp_path / "out"), "--token", token], world)
    assert code == 0, capsys.readouterr().out
    orgs = {b["org"] for _, b in world.log if isinstance(b, dict) and "org" in b}
    assert orgs == {"acme"}
