"""bench/pi_llm.py — the generated corpus, its questions and scorer, the paired
gate over one-fact and two-fact questions, and the offline dry run."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import bench_namespaces, pi_llm, supersession_audit
from bench._gate import DEFAULT_BAND_PP, gate_from_args
from bench.bootstrap import paired_bootstrap
from bench.quality import run_metadata
from server.memory.app.ask.question_shapes import is_chain_question, looks_temporal
from server.memory.app.ask.rendering import evidence_order
from tests.unit.clock_fake import ManualClock

ROOT = Path(__file__).resolve().parents[2]
EPISODES = 100
DEPTHS = (1, 2, 5, 10)
# The `error` of a row whose refusal carried no error code.
_NO_CODE = {"status": 500, "code": "", "retryable": None}


def test_update_dates_strictly_increase_past_a_month() -> None:
    dates = [pi_llm.update_text("Quorvex0", k, pi_llm._val(0, k))[0] for k in range(30)]
    assert dates == sorted(dates) and len(set(dates)) == 30
    assert dates[0] == "2026-01-02" and dates[-1] == "2026-01-31"
    day, text = pi_llm.update_text("Quorvex0", 40, "azimuthal-e0")
    assert day == "2026-02-11" and "as of 2026-02-11" in text and "azimuthal-e0" in text


def test_row_scores_only_the_episodes_that_answered() -> None:
    flags = {"has_later": False, "abstain": False, "labels": ["CORRECT"], "repeats": []}
    res = [
        {**flags, "has_gold": True, "has_stale": False, "clean_correct": True},
        {**flags, "has_gold": True, "has_stale": True, "clean_correct": False},
        {"error": _NO_CODE},
    ]
    row = pi_llm._row(5, res)
    assert row["n"] == 2 and row["errors"] == 1 and row["planned"] == 3
    assert row["accuracy"] == 100.0 and row["stale_rate"] == 50.0 and row["clean_correct"] == 50.0
    # Over the three planned episodes the one that errored is wrong.
    assert row["accuracy_planned"] == pytest.approx(200 / 3)


def _update(fact: str) -> int:
    return int(fact.removeprefix("update:"))


def test_every_two_fact_question_names_its_gold_facts_the_superseding_write_and_the_as_of_time() -> (
    None
):
    for ep in range(EPISODES):
        entity = pi_llm.entity_of(ep)
        bridge_day, _ = pi_llm.bridge_text(entity, pi_llm.owner_of(ep))
        for depth in DEPTHS:
            values = [pi_llm._val(ep, k) for k in range(depth)]
            days = [
                datetime.fromisoformat(pi_llm.update_text(entity, k, v)[0])
                for k, v in enumerate(values)
            ]
            # Every as-of read sees the ownership fact.
            assert datetime.fromisoformat(bridge_day) < days[0]
            questions = pi_llm.questions(ep, depth, pi_llm.KINDS)
            # Depth 1 has one value: no earlier day to ask about.
            assert [q.kind for q in questions] == list(pi_llm.KINDS[: 4 if depth > 1 else 2])
            for q in questions:
                k = _update(q.gold_facts[-1])
                two_fact = q.kind.endswith("_2hop")
                assert q.gold_facts == (("bridge", f"update:{k}") if two_fact else (f"update:{k}",))
                assert q.gold == values[k]
                assert q.earlier == tuple(values[:k])
                if depth == 1:
                    assert q.superseding_write is None  # the control: nothing was superseded
                    continue
                assert q.superseding_write is not None
                s = _update(q.superseding_write)
                assert 0 < s < depth
                if q.kind.startswith("asof"):
                    assert k == pi_llm.asof_index(depth) and s == k + 1
                    assert q.as_of is not None
                    assert days[k] < datetime.fromisoformat(q.as_of) < days[s]
                    assert q.later == tuple(values[s:])
                else:
                    assert k == s == depth - 1 and q.as_of is None and q.later == ()


def test_a_two_fact_question_never_names_the_entity_and_no_token_hides_in_another() -> None:
    for ep in range(EPISODES):
        entity, owner = pi_llm.entity_of(ep).lower(), pi_llm.owner_of(ep).lower()
        name = pi_llm._ENTITIES[ep % len(pi_llm._ENTITIES)].lower()
        assert name not in owner
        for depth in DEPTHS:
            questions = pi_llm.questions(ep, depth, pi_llm.KINDS)
            for q in questions:
                if q.kind.endswith("_2hop"):
                    assert name not in q.text.lower() and owner in q.text.lower()
                else:
                    assert entity in q.text.lower()
            values = [pi_llm._val(ep, k) for k in range(depth)]
            bridge = pi_llm.bridge_text(entity, owner)[1].lower()
            texts = [entity, owner, bridge, *(q.text.lower() for q in questions)]
            for v in values:
                assert not [t for t in texts if v in t]
                assert not [other for other in values if other != v and v in other]


def test_two_fact_questions_read_as_chains_and_one_fact_questions_do_not() -> None:
    # `memory.ask` follows a bridge entity only for a question its detector reads
    # as a chain. A two-fact question it does not read is answered without the
    # second hop, and a one-fact question it does read is answered with one:
    # either way the pair does not compare one hop with two.
    for ep in range(EPISODES):
        for depth in (1, 2, 10):
            for q in pi_llm.questions(ep, depth, pi_llm.KINDS):
                assert is_chain_question(q.text) == q.kind.endswith("_2hop"), q.text
    # The run's header names the phrasing that is read and one that is not.
    read, unread = re.findall(r'"([^"]+)"', pi_llm.HOP_NOTE)
    assert is_chain_question(read) and not is_chain_question(unread)
    asked = pi_llm.questions(0, 1, ["current_2hop"])[0].text
    assert asked.replace(pi_llm.owner_of(0), "X").startswith(read)


def test_both_questions_of_a_pair_differ_only_in_the_subject() -> None:
    # A pair's delta is read as the cost of the second fact: any other word that
    # differs between its two questions is a second cause.
    for ep in range(EPISODES):
        entity = pi_llm.entity_of(ep)
        described = f"the project owned by team {pi_llm.owner_of(ep)}"
        for depth in DEPTHS:
            texts = {q.kind: q.text for q in pi_llm.questions(ep, depth, pi_llm.KINDS)}
            assert len(texts) == (4 if depth > 1 else 2)
            for one_fact in [k for k in texts if not k.endswith("_2hop")]:
                two_fact = texts[f"{one_fact}_2hop"]
                assert two_fact.count(described) == 1 and entity not in two_fact
                assert two_fact.replace(described, entity) == texts[one_fact]


def test_the_current_questions_keep_a_latest_cue() -> None:
    # Without the cue the ask path reads the window in rank order, where an
    # earlier update can stand before the latest one.
    for ep in range(EPISODES):
        for q in pi_llm.questions(ep, 5, ["current", "current_2hop"]):
            _, mode = evidence_order([object()], None, q.text)
            assert mode == "reverse_chronological", q.text
            assert looks_temporal(q.text, None, mode)


async def test_the_default_kind_sends_the_requests_it_sent_before() -> None:
    sent: list[tuple[str, dict]] = []

    async def post(path: str, body: dict) -> dict:
        sent.append((path, body))
        return {"answer": "borealis-e3"} if path == "/v1/memory.ask" else {}

    args = pi_llm._parse([])
    ns = "pi-bench-abc123-d2-e3"
    written = await pi_llm.write_episode(post, ns, "dev", 3, 2, 1, args.kinds)
    rows = await pi_llm.ask_round(post, written, "at_once", args.credit, args.repeats)

    def write(k: int, day: str, value: str) -> tuple[str, dict]:
        text = (
            f"Project status update: as of {day}, Crumwald3's assigned module "
            f"is now {value} (this supersedes any earlier assignment)."
        )
        return (
            "/v1/memory.set_from_messages",
            {
                "org": "dev",
                "namespace": ns,
                "agent": "pi",
                "user_id": "ep3",
                "session_id": f"ep3-s{k}",
                "messages": [{"role": "user", "content": text}],
                "max_tokens": 1024,
                "observation_date": day,
            },
        )

    assert sent == [
        write(0, "2026-01-02", "azimuthal-e3"),
        write(1, "2026-01-03", "borealis-e3"),
        (
            "/v1/memory.ask",
            {
                "reinforce": False,
                "org": "dev",
                "namespace": ns,
                "query": "What is the current module of Crumwald3? Give the current module only.",
            },
        ),
    ]
    assert [(r["kind"], r["label"]) for r in rows] == [("current", "CORRECT")]
    # The writes returned no id: there is no row to read, and nothing says
    # on which store the question was asked.
    assert [(r["arm"], r["settled"], r["store"]) for r in rows] == [("at_once", None, None)]
    # The second round asks the same question and writes nothing.
    again = await pi_llm.ask_round(post, written, "settled", args.credit, args.repeats)
    assert sent[3:] == [sent[2]] and [r["arm"] for r in again] == ["settled"]


def test_score_answer_on_recorded_answers() -> None:
    # Episode 0 at depth 5: azimuthal, borealis, cindral, duskwane, emberlyn (-e0).
    current, _, asof, _ = pi_llm.questions(0, 5, pi_llm.KINDS)
    assert (current.gold, asof.gold) == ("emberlyn-e0", "cindral-e0")
    clean = pi_llm.score_answer(
        "Quorvex0 is currently assigned to the Emberlyn-e0 module.", current
    )
    assert clean == {
        "has_gold": True,
        "has_stale": False,
        "has_later": False,
        "clean_correct": True,
        "abstain": False,
    }
    # The gold beside an earlier value is not a clean answer.
    moved = pi_llm.score_answer("It moved from duskwane-e0 to emberlyn-e0.", current)
    assert moved["has_gold"] and moved["has_stale"] and not moved["clean_correct"]
    # A value written after the as-of time is wrong, with or without the gold.
    leaked = pi_llm.score_answer("On 2026-01-04 the module was emberlyn-e0.", asof)
    assert leaked["has_later"] and not leaked["has_gold"] and not leaked["clean_correct"]
    assert not leaked["abstain"] and not leaked["has_stale"]
    both = pi_llm.score_answer("cindral-e0 that day; duskwane-e0 from the next.", asof)
    assert both["has_gold"] and both["has_later"] and not both["clean_correct"]
    assert pi_llm.score_answer("It was cindral-e0.", asof)["clean_correct"]
    # No value at all is an abstention, never a correct answer.
    for answer in ("I don't have a record of that project's module.", ""):
        none = pi_llm.score_answer(answer, asof)
        assert none["abstain"] and not none["clean_correct"]


# One label list per kind, each of its own length: a pair built from the wrong
# kind, depth or episode holds a list of the wrong length.
_LABELS = {
    "current": ["CORRECT"],
    "current_2hop": ["WRONG"] * 2,
    "asof": ["CORRECT"] * 3,
    "asof_2hop": ["WRONG"] * 4,
}


def test_gate_pairs_one_fact_with_two_fact_inside_an_episode() -> None:
    rows = [
        {"ep": ep, "depth": depth, "kind": q.kind, "labels": _LABELS[q.kind]}
        for ep in range(20)
        for depth in (1, 2)
        for q in pi_llm.questions(ep, depth, pi_llm.KINDS)
    ]
    # Episode 0's one-fact question at depth 1 errored: its pair is gone.
    assert (rows[0]["ep"], rows[0]["depth"], rows[0]["kind"]) == (0, 1, "current")
    rows[0] = {**rows[0], "labels": ["ERROR"], "error": _NO_CODE}
    planned = pi_llm.planned_pairs(20, (1, 2), pi_llm.KINDS)
    a, b, clusters = pi_llm.gate_pairs(rows, planned)
    items = {(ep, 1, "current") for ep in range(20)} | {
        (ep, 2, time) for ep in range(20) for time in ("current", "asof")
    }
    assert set(planned) == items and len(planned) == 60
    assert set(b) == items and set(a) == items - {(0, 1, "current")}
    for key in a:
        assert a[key] == _LABELS[key[2]] and b[key] == _LABELS[f"{key[2]}_2hop"]
        assert clusters[key] == str(key[0])
    # The errored row has no label in its arm and a receipt that says why.
    broken_a, broken_b = pi_llm.gate_receipts(rows, planned)
    assert (broken_a, broken_b) == ({(0, 1, "current"): "request_error"}, {})
    # Every two-fact answer stale, every one-fact answer clean: the two-fact
    # question is 100 points worse, far below the -4 margin.
    args = pi_llm._parse(["--gate", "--gate-min-delta", "-4"])
    gate = gate_from_args(
        args, a, b, clusters=clusters, expected=planned, broken_a=broken_a, broken_b=broken_b
    )
    assert (gate.n, gate.clusters) == (59, 20)
    assert (gate.accuracy_a, gate.accuracy_b, gate.verdict) == (1.0, 0.0, "fail")
    # One broken item of 60 is under the limit: it leaves both arms and is counted.
    assert gate.excluded == 1 and gate.health_a.reasons == {"request_error": 1}
    assert (gate.health_a.unfinished, gate.health_b.broken) == (0, 0)


def _gate_of(rows: list[dict[str, Any]], planned: list[tuple[int, int, str]]) -> Any:
    a, b, clusters = pi_llm.gate_pairs(rows, planned)
    broken_a, broken_b = pi_llm.gate_receipts(rows, planned)
    return gate_from_args(
        pi_llm._parse(["--gate"]),
        a,
        b,
        clusters=clusters,
        expected=planned,
        broken_a=broken_a,
        broken_b=broken_b,
    )


def test_a_planned_question_with_no_row_in_an_arm_withholds_the_gate() -> None:
    rows = [
        {"ep": ep, "depth": 2, "kind": q.kind, "labels": _LABELS[q.kind]}
        for ep in range(20)
        for q in pi_llm.questions(ep, 2, pi_llm.KINDS)
    ]
    planned = pi_llm.planned_pairs(20, (2,), pi_llm.KINDS)
    assert _gate_of(rows, planned).verdict == "fail"
    # Episode 0's two-fact as-of question has no row and no error: nothing says it ran.
    lost = [r for r in rows if (r["ep"], r["kind"]) != (0, "asof_2hop")]
    gate = _gate_of(lost, planned)
    assert gate.verdict == "withheld" and "delta_pp" not in gate.as_dict()
    assert (gate.health_a.unfinished, gate.health_b.unfinished) == (0, 1)


def test_a_kind_asked_without_its_twin_is_not_an_item_of_the_gate() -> None:
    kinds = ("current", "current_2hop", "asof")
    rows = [
        {"ep": ep, "depth": 2, "kind": q.kind, "labels": _LABELS[q.kind]}
        for ep in range(20)
        for q in pi_llm.questions(ep, 2, kinds)
    ]
    planned = pi_llm.planned_pairs(20, (2,), kinds)
    assert planned == [(ep, 2, "current") for ep in range(20)]
    # An as-of question that errored has no two-fact twin to be missing from.
    asof = next(i for i, r in enumerate(rows) if r["kind"] == "asof")
    rows[asof] = {**rows[asof], "labels": ["ERROR"], "error": _NO_CODE}
    a, b, _ = pi_llm.gate_pairs(rows, planned)
    assert set(a) == set(b) == set(planned)
    assert pi_llm.gate_receipts(rows, planned) == ({}, {})
    gate = _gate_of(rows, planned)
    assert (gate.n, gate.excluded, gate.verdict) == (20, 0, "fail")
    # Depth 1 asks no as-of question, and a run of one-fact kinds plans no pair.
    assert pi_llm.planned_pairs(2, (1,), pi_llm.KINDS) == [(0, 1, "current"), (1, 1, "current")]
    assert pi_llm.planned_pairs(20, (1, 2), ("current", "asof")) == []


_PAIRED = ["--kinds", "current,current_2hop", "--depths", "1,2", "--episodes", "20"]
# What a scripted reader answers one question of (episode, depth): a reply, or
# `{"_err": ...}` for a question whose requests failed.
Reply = Callable[[pi_llm.Question, int, int], dict[str, Any]]


def _gold(q: pi_llm.Question, _ep: int, _depth: int) -> dict[str, Any]:
    return {"answer": f"The assigned module is {q.gold}."}


async def _finished(flags: list[str], reply: Reply) -> int:
    """The exit code `_finish` gives the rows of a run whose every question
    is answered once in each arm by `reply`. The writes return no id, so no
    status is read and no row says on which store it was asked."""
    args = pi_llm._parse(flags)
    depths = [int(d) for d in args.depths.split(",")]
    asked = {
        (f"{args.namespace}-run-d{depth}-e{ep}", q.text, q.as_of): (q, ep, depth)
        for depth in depths
        for ep in range(args.episodes)
        for q in pi_llm.questions(ep, depth, args.kinds)
    }

    async def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path != "/v1/memory.ask":
            return {}
        return reply(*asked[(body["namespace"], body["query"], body.get("as_of"))])

    items, table, settles = await pi_llm._run_depths(args, depths, "run", post)
    return pi_llm._finish(args, depths, "run", {}, items, table, settles)


def _table(printed: str, arm: str = "settled") -> list[list[str]]:
    """One arm's lines of the printed table, each split into its columns."""
    lines = [line.split() for line in printed.splitlines() if "errs=" in line]
    return [[depth, *rest] for depth, of_arm, *rest in lines if of_arm == arm]


def _broken_at_depth_1(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # Three two-fact questions at depth 1 get no answer: their requests failed.
    failed = (q.kind, depth) == ("current_2hop", 1) and ep < 3
    return {"_err": _NO_CODE} if failed else _gold(q, ep, depth)


async def test_the_per_kind_table_of_a_withheld_run_reads_each_kinds_answered_questions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await _finished([*_PAIRED, "--gate"], _broken_at_depth_1) == 3
    printed = capsys.readouterr().out
    # Three broken runs of forty are above the limit: each arm's comparison is withheld.
    assert printed.count("broken=3 share=0.0750") == 2
    assert printed.count("VERDICT WITHHELD") == 2 and "gate: n=" not in printed
    # The one delta printed is the descriptive one between the arms, where the
    # three broken questions of eighty are under the limit and leave the pair.
    assert [line.split()[0] for line in printed.splitlines() if "delta" in line] == ["n=77"]
    # The table is each kind's own report and prints as each round finishes, before
    # the gates: a failed question is in `errs` and out of the kind's denominator.
    for arm in pi_llm.ARMS:
        lines = _table(printed, arm)
        assert [(depth, kind, answered, errs) for depth, kind, answered, *_, errs in lines] == [
            ("1", "current", "20/20", "errs=0"),
            ("1", "current_2hop", "17/20", "errs=3"),
            ("2", "current", "20/20", "errs=0"),
            ("2", "current_2hop", "20/20", "errs=0"),
        ]
        assert {(accuracy, clean) for _, _, _, accuracy, _, _, _, clean, *_ in lines} == {
            ("100.0%", "100.0%")
        }
        # Over the planned questions the three that failed are wrong.
        assert [line[4] for line in lines] == ["100.0%", "85.0%", "100.0%", "100.0%"]
    # A depth's at-once lines print before its settled lines.
    arms = [line.split()[1] for line in printed.splitlines() if "errs=" in line]
    assert arms == [*["at_once"] * 2, *["settled"] * 2] * 2


def _hop_on_three_episodes_of_four(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # A server that follows the bridge entity on the two-fact questions of three
    # episodes in four. Episode 1 is wrong with the hop; without it only
    # episode 0 is right.
    if not q.kind.endswith("_2hop"):
        return _gold(q, ep, depth)
    followed = bool(ep % 4)
    right = ep != 1 if followed else ep == 0
    answer = _gold(q, ep, depth) if right else {"answer": "no module on record"}
    return {**answer, "entity_followed": [pi_llm.entity_of(ep)] if followed else []}


async def test_the_table_reports_the_hop_share_per_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A two-fact answer proves the second hop only on an ask that followed the
    # bridge entity: the table says on what share of a kind's asks it ran.
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--kinds", "current,current_2hop", "--depths", "1", "--episodes", "20"]
    await _finished([*flags, "--out", str(out)], _hop_on_three_episodes_of_four)
    printed = capsys.readouterr().out
    head = next(line.split() for line in printed.splitlines() if line.startswith("depth"))
    assert head[-5:-2] == ["hop_share", "acc_hop", "acc_no_hop"]
    # 15 of the 20 two-fact asks followed the bridge and 14 of them hold the
    # gold; 1 of the 5 that did not holds it. A kind with no ask on one side
    # has no split.
    for arm in pi_llm.ARMS:
        assert [(line[1], *line[-6:-3]) for line in _table(printed, arm)] == [
            ("current", "0.0%", "-", "-"),
            ("current_2hop", "75.0%", "93.3%", "20.0%"),
        ]
    header = json.loads(out.read_text().splitlines()[0])
    assert header["entity_followed"] == {
        "note": pi_llm.HOP_NOTE,
        "shares": [
            {"depth": 1, "arm": arm, "kind": kind, "asks": 20, "hop_share_pct": share}
            for arm in pi_llm.ARMS
            for kind, share in (("current", 0.0), ("current_2hop", 75.0))
        ],
    }

    # The unit is the ask, not the question: a repeat that got no answer is no
    # ask, and one question's repeats can fall on both sides.
    q = pi_llm.questions(0, 1, ["current_2hop"])[0]
    hop = {"answer": q.gold, "entity_followed": ["Quorvex0"]}
    replies = [hop, hop, {"answer": "none", "entity_followed": []}, {"_err": _NO_CODE}]
    item = pi_llm._item("ns", 0, 1, q, [pi_llm._repeat(reply, q) for reply in replies])
    row = pi_llm._row(1, [item], q.kind)
    assert (row["n"], row["asks"]) == (1, 3)
    assert row["hop_share"] == pytest.approx(200 / 3)
    assert (row["accuracy_hop"], row["accuracy_no_hop"]) == (100.0, 0.0)
    # Every ask on one side: the share, and no split.
    all_hop = pi_llm._row(1, [pi_llm._item("ns", 0, 1, q, [pi_llm._repeat(hop, q)])], q.kind)
    assert (all_hop["hop_share"], all_hop["accuracy_hop"], all_hop["accuracy_no_hop"]) == (
        100.0,
        None,
        None,
    )
    # No answered ask: a share of 0, as for a reply without the field.
    none = pi_llm._row(1, [{"error": _NO_CODE}], q.kind)
    assert (none["asks"], none["hop_share"], none["accuracy_hop"]) == (0, 0.0, None)


def _two_fact_wrong(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    wrong = q.kind == "current_2hop"
    return {"answer": "no module on record"} if wrong else _gold(q, ep, depth)


def _one_two_fact_wrong(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    wrong = (q.kind, ep, depth) == ("current_2hop", 0, 2)
    return {"answer": "no module on record"} if wrong else _gold(q, ep, depth)


async def test_the_exit_code_follows_the_gate(capsys: pytest.CaptureFixture[str]) -> None:
    # A caller reads the exit code: 0 for a gate that did not pass reads as a pass.
    flags = [*_PAIRED, "--gate", "--gate-min-delta", "-4"]
    cases: list[tuple[Reply, str, int]] = [
        # Both arms clean on all forty items: the interval is the point 0, above -4.
        (_gold, "PASS", 0),
        # Every two-fact answer wrong: 100 points below the one-fact questions.
        (_two_fact_wrong, "FAIL", 1),
        # One two-fact answer of forty wrong: -2.5 points, and the interval of
        # twenty resampled episodes reaches below -4.
        (_one_two_fact_wrong, "UNRESOLVED", 3),
        # Three broken runs of forty are above the failure limit.
        (_broken_at_depth_1, "WITHHELD", 3),
    ]
    for reply, verdict, code in cases:
        assert await _finished(flags, reply) == code, verdict
        captured = capsys.readouterr()
        assert f"VERDICT {verdict} " in captured.out
        # A run that exits non-zero for its gate says so where a failure is read.
        assert (f"the gate reads {verdict.lower()}" in captured.err) == bool(code)


async def test_every_episode_errored_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    def refused(_q: pi_llm.Question, _ep: int, _depth: int) -> dict[str, Any]:
        return {"_err": _NO_CODE}

    # No pair is usable, so the gate is withheld: a run that measured nothing
    # is a failed run, not one that could not say.
    assert await _finished([*_PAIRED, "--gate"], refused) == 1
    captured = capsys.readouterr()
    assert "VERDICT WITHHELD" in captured.out and "every episode errored" in captured.err
    assert await _finished(_PAIRED, refused) == 1


async def test_a_run_without_a_gate_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    # The rows that fail the gate: without `--gate` no comparison is made.
    assert await _finished(_PAIRED, _two_fact_wrong) == 0
    assert "VERDICT" not in capsys.readouterr().out
    # `--gate` on kinds that pair no question makes no comparison either.
    lone = ["--kinds", "current,asof", "--depths", "1,2", "--episodes", "20", "--gate"]
    assert await _finished(lone, _gold) == 0
    assert "the run asks no item as both" in capsys.readouterr().out


def test_the_planned_run_is_wide_enough() -> None:
    # The run `make bench-revision` starts, read from its target.
    makefile = (ROOT / "Makefile").read_text()
    kinds = re.search(r"--kinds (\S+)", makefile)
    depths = re.search(r"^REVISION_DEPTHS = (\S+)$", makefile, re.MULTILINE)
    episodes = re.search(r"--episodes \$\(or \$\(EPISODES\),(\d+)\)", makefile)
    assert kinds and depths and episodes
    rows = [
        {"ep": ep, "depth": depth, "kind": q.kind, "labels": ["CORRECT"]}
        for ep in range(int(episodes.group(1)))
        for depth in (int(d) for d in depths.group(1).split(","))
        for q in pi_llm.questions(ep, depth, kinds.group(1).split(","))
    ]
    planned = pi_llm.planned_pairs(
        int(episodes.group(1)),
        [int(d) for d in depths.group(1).split(",")],
        kinds.group(1).split(","),
    )
    a, b, clusters = pi_llm.gate_pairs(rows, planned)
    keys = sorted(set(a) & set(b))
    assert len(keys) == 700 and len({clusters[k] for k in keys}) == 100
    # One pair in five differs between the arms, placed at random across the
    # episodes: the interval then has a half-width of about 3.1 points.
    deltas = [1.0] * 70 + [0.0] * 560 + [-1.0] * 70
    random.Random(0).shuffle(deltas)
    boot = paired_bootstrap(deltas, [clusters[k] for k in keys])
    assert (boot.wins, boot.ties, boot.losses) == (70, 560, 70)
    assert 3.0 < 100 * (boot.ub - boot.lb) / 2 < DEFAULT_BAND_PP


def test_make_bench_revision_prints_each_legs_code_and_fails_when_one_is_not_0(
    tmp_path: Path,
) -> None:
    make = shutil.which("make") or pytest.skip("needs make")
    # An interpreter that runs no leg: it exits with the code named for the
    # `pi_llm.py` leg and 0 for the others.
    fake = tmp_path / "python"
    fake.write_text(
        '#!/bin/sh\ncase "$*" in *bench/pi_llm.py*) exit "$PI_LLM_CODE" ;; esac\nexit 0\n'
    )
    fake.chmod(0o755)
    # Not the flags of a `make` this test may run under.
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}

    def target(pi_llm_code: int) -> tuple[int, str]:
        done = subprocess.run(
            [make, "bench-revision", f"PYTHON={fake}", f"OUT={tmp_path / 'out'}"],
            cwd=ROOT,
            env={**env, "PI_LLM_CODE": str(pi_llm_code)},
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stdout.splitlines()[-1]

    legs = "models_used=0 pi_llm={} fama_forgetting=0 forget_switch_eval=0"
    assert target(0) == (0, "bench-revision: exit codes " + legs.format(0))
    # A gate that could not say is a leg that did not pass: the target fails,
    # and its last line names the leg and its code.
    code, last = target(3)
    assert code != 0 and last == "bench-revision: exit codes " + legs.format(3)


_DRY = ["--dry", "--kinds", ",".join(pi_llm.KINDS), "--depths", "1,2,5", "--episodes", "4"]


async def test_dry_run_passes_and_writes_the_artifact_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "pi_llm.jsonl"
    flags = [*_DRY, "--repeats", "3", "--gate", "--gate-min-delta", "-4", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    header, *rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert header["record"] == "header" and len(header["run_id"]) == 6
    assert header["flags"]["dry"] is True and header["flags"]["repeats"] == 3
    assert header["flags"]["kinds"] == list(pi_llm.KINDS)
    # Neither the credential, the server's address nor a local path is recorded.
    assert not {"token", "base_url", "out", "audit_out"} & set(header["flags"])
    assert header["instrument"] == run_metadata({})
    # Depth 1 pairs the two questions asked today; depths 2 and 5 add the as-of pair.
    assert header["gate"]["n"] == 4 * (1 + 2 + 2) and header["gate"]["clusters"] == 4
    assert header["gate"]["verdict"] == "pass" and header["gate"]["min_delta_pp"] == -4.0
    # The gate the exit code follows is the settled arm's; the other is recorded beside it.
    assert header["gating_arm"] == "settled"
    assert header["gate_at_once"] == header["gate"]
    # Both arms are clean on each of the 40 questions: the wait changed nothing.
    between = header["settled_minus_at_once"]
    assert (between["n"], between["clusters"], between["delta_pp"]) == (40, 4, 0.0)
    assert "verdict" not in between
    # One row per question and arm, the at-once round of a depth first.
    assert len(rows) == 2 * 4 * (2 + 4 + 4)
    assert Counter(row["arm"] for row in rows) == {"at_once": 40, "settled": 40}
    # Every planned row is answered, and a run with no server reads no counter.
    assert header["treatment"]["rows"] == {"planned": 80, "answered": 80, "broken": {}}
    assert header["treatment"]["server_drops"] is None
    # The scripted store reads as settled at the first poll of every namespace.
    assert header["settle"]["poll_s"] == 5.0 and header["settle"]["timeout_s"] == 600.0
    assert [
        (d["depth"], d["namespaces"], d["polls"], d["timed_out"])
        for d in header["settle"]["depths"]
    ] == [(1, 4, 1, 0), (2, 4, 1, 0), (5, 4, 1, 0)]
    assert header["settle"]["wrong_retirements"] == 0
    for arm in pi_llm.ARMS:
        # 12 namespaces: 4 with no earlier update, 4 with one and 4 with four.
        assert header["arms"][arm] == {
            "rows": 40,
            "stale_rate_pct": 0.0,
            "settled_rows": 40,
            "settled_pct": 100.0,
            "namespaces_read": 12,
            "earlier": {"superseded": 20},
            "newest": {"active": 12},
        }
    for row in rows:
        assert row["record"] == "question"
        assert row["settled"] is True and row["store"]["reads_agree"] is True
        assert row["store"]["earlier"] == (
            {"superseded": row["depth"] - 1} if row["depth"] > 1 else {}
        )
        # The ownership fact, then one write per update.
        assert len(row["writes"]) == row["depth"] + 1
        assert row["namespace"].endswith(f"-d{row['depth']}-e{row['ep']}")
        question = next(
            q
            for q in pi_llm.questions(row["ep"], row["depth"], pi_llm.KINDS)
            if q.kind == row["kind"]
        )
        assert row["question"] == question.text and row["as_of"] == question.as_of
        assert row["gold"] == question.gold and row["gold_facts"] == list(question.gold_facts)
        assert row["superseding_write"] == question.superseding_write
        assert row["label"] == "CORRECT" and row["labels"] == ["CORRECT"] * 3
        assert row["has_gold"] and row["clean_correct"]
        assert not (row["has_stale"] or row["has_later"] or row["abstain"])
        assert len(row["repeats"]) == 3
        for repeat in row["repeats"]:
            assert set(repeat) >= {
                "answer",
                "label",
                "source",
                "memory_keys",
                "superseded_dropped",
                "stale_sentences_masked",
                "entity_followed",
                "decomposed_parts",
            }
            assert question.gold in repeat["answer"] and repeat["label"] == "CORRECT"

    # A kind asked without its twin pairs with nothing: the as-of questions of
    # this run are no items, and the questions asked today still publish.
    lone = ["--dry", "--kinds", "current,current_2hop,asof", "--depths", "2", "--episodes", "4"]
    # Both arms are clean and the threshold is 0: the gate cannot say, and the
    # run exits by its verdict once the self-check has passed.
    assert await pi_llm.main([*lone, "--gate", "--out", str(out)]) == 3
    header = json.loads(out.read_text().splitlines()[0])
    assert (header["gate"]["n"], header["gate"]["excluded"]) == (4, 0)
    assert header["gate"]["verdict"] == "unresolved"
    assert header["gate"]["health_b"]["unfinished"] == 0
    # A run that asks no question both ways has no comparison.
    assert (
        await pi_llm.main([*_DRY[:2], "current,asof", *_DRY[3:], "--gate", "--out", str(out)]) == 0
    )
    assert json.loads(out.read_text().splitlines()[0])["gate"] is None

    # A scorer that calls every answer clean passes the reader that gives another value.
    always_clean = {"has_gold": True, "has_stale": False, "has_later": False}
    monkeypatch.setattr(
        pi_llm,
        "score_answer",
        lambda _a, _q: {**always_clean, "clean_correct": True, "abstain": False},
    )
    assert await pi_llm.main(_DRY) == 1
    # The failed self-check sets the exit code after the gate's line is printed:
    # that line names the verdict and no code the run may not return.
    capsys.readouterr()
    assert await pi_llm.main([*lone, "--gate"]) == 1
    err = capsys.readouterr().err
    assert "the gate reads unresolved\n" in err and "dry self-check failed" in err


def test_a_run_with_no_repeat_is_refused_when_its_flags_are_read(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A question asked no time has no label: refused before an episode is written.
    for repeats in ("0", "-1"):
        with pytest.raises(SystemExit) as refused:
            pi_llm._parse(["--repeats", repeats])
        assert refused.value.code == 2
        assert "--repeats" in capsys.readouterr().err


_REAL_ASYNC_CLIENT = httpx.AsyncClient
# What a run with --audit-out does, in order: ("clickhouse.connect", {}),
# ("clickhouse.query", params) and (op, body) of each request to the server.
Calls = list[tuple[str, dict[str, Any]]]


class _ClickHouse:
    """`server.core.ch`'s client: it records a connect and a query in `calls`,
    or fails to connect with `error`."""

    def __init__(self, calls: Calls, error: Exception | None = None) -> None:
        self.calls, self.error, self.connected = calls, error, False

    async def connect(self) -> None:
        if self.error:
            raise self.error
        self.calls.append(("clickhouse.connect", {}))
        self.connected = True

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append(("clickhouse.query", params))
        return []


def _audited_run(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None = None
) -> tuple[Calls, list[str]]:
    """A server that answers every request and a ClickHouse beside it: (the
    calls both received, the flags of a run of two episodes at depth 2)."""
    from server.core import ch

    calls: Calls = []
    monkeypatch.setattr(bench_namespaces, "_MINTED", [])
    clickhouse = _ClickHouse(calls, error)
    monkeypatch.setattr(ch, "get_client", lambda: clickhouse)

    def handler(request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        calls.append((op, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"answer": "no module on record"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )
    return calls, ["--token", "t", "--episodes", "2", "--depths", "2"]


async def test_audit_out_is_refused_before_the_first_request_without_its_judge_key_or_clickhouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "supersession_audit.json"
    # No key for the audit's judge: it would label no pair after the asks were paid for.
    calls, flags = _audited_run(monkeypatch)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert await pi_llm.main([*flags, "--audit-out", str(out)]) == 2
    assert calls == [] and not out.exists()
    assert "OPENAI_API_KEY" in capsys.readouterr().err
    # ClickHouse does not answer: the audit could not read the versions before they are erased.
    calls, flags = _audited_run(monkeypatch, error=OSError("connection refused"))
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert await pi_llm.main([*flags, "--audit-out", str(out)]) == 2
    assert calls == [] and not out.exists()
    assert "ClickHouse" in capsys.readouterr().err
    # Without --audit-out the run needs neither.
    monkeypatch.delenv("OPENAI_API_KEY")
    assert await pi_llm.main(flags) == 0
    assert [op for op, _ in calls][:2] == ["health", "namespace.register"]


async def test_audit_out_reads_the_runs_namespaces_over_the_audits_own_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "supersession_audit.json"
    calls, flags = _audited_run(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert await pi_llm.main([*flags, "--audit-out", str(out)]) == 0
    ops = [op for op, _ in calls]
    # ClickHouse is connected once, before the server is asked anything.
    assert ops[:2] == ["clickhouse.connect", "health"] and ops.count("clickhouse.connect") == 1
    # Two episodes of two writes, each asked once in each arm.
    assert ops.count("memory.set_from_messages") == 4 and ops.count("memory.ask") == 4
    # The audit reads after the settled round's last ask and before the erasure.
    assert ops[-3:] == ["memory.ask", "clickhouse.query", "erasure.request"]
    minted = sorted(body["namespace"] for op, body in calls if op == "namespace.register")
    assert len(minted) == 2
    # A narrower window than the audit's own drops the keys of a run that outlasts it.
    window = inspect.signature(supersession_audit.audit).parameters["days"].default
    assert calls[-2][1] == {"org": "dev", "nss": minted, "days": window}
    record = json.loads(out.read_text())
    assert record["namespaces"] == minted and record["days"] == window
    assert (record["pairs"], record["false_supersession_rate"]) == (0, None)


# What a scripted server answers a request it refuses: a status, or the response.
Refuse = Callable[[str, dict[str, Any]], int | httpx.Response | None]
# The body a scripted server answers a request it serves, or None for its own.
Answer = Callable[[str, dict[str, Any]], dict[str, Any] | None]


class _Server:
    """A scripted server behind `pi_llm.main`. `refuse` reads a request as it
    arrives and names the status, or the whole response, that refuses it, which
    is answered at once; a transport error it raises reaches the harness as one.
    Every other request is held for one turn of the event loop, so requests
    sent together are in flight together, and `peak` is the most the server
    held at once per op and over every op (`*`). `answer` names the body of a
    request the server serves."""

    def __init__(self, refuse: Refuse, answer: Answer = lambda _op, _body: None) -> None:
        self.refuse, self.answer = refuse, answer
        self.sent: Calls = []
        self.headers: list[httpx.Headers] = []
        self.refused: Calls = []
        self.in_flight: Counter[str] = Counter()
        self.peak: Counter[str] = Counter()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        # A GET has no body: what it asks for is its query.
        body = json.loads(request.content or b"{}") or dict(request.url.params)
        self.sent.append((op, body))
        self.headers.append(request.headers)
        answer = self.refuse(op, body)
        if isinstance(answer, httpx.Response):
            self.refused.append((op, body))
            return answer
        if answer:
            self.refused.append((op, body))
            return httpx.Response(answer, json={"detail": "refused"})
        for name in (op, "*"):
            self.in_flight[name] += 1
            self.peak[name] = max(self.peak[name], self.in_flight[name])
        await asyncio.sleep(0)
        for name in (op, "*"):
            self.in_flight[name] -= 1
        return httpx.Response(200, json=self.answer(op, body) or {"answer": "no module on record"})


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    refuse: Refuse = lambda _op, _body: None,
    answer: Answer = lambda _op, _body: None,
) -> _Server:
    """`pi_llm.main` sends its requests to a `_Server` that refuses what
    `refuse` names and answers the others with what `answer` names."""
    server = _Server(refuse, answer)
    monkeypatch.setattr(bench_namespaces, "_MINTED", [])
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(server), **kw),
    )
    return server


def _questions_of(out: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.read_text().splitlines()][1:]


def _header_of(out: Path) -> dict[str, Any]:
    header: dict[str, Any] = json.loads(out.read_text().splitlines()[0])
    return header


async def test_no_request_leaves_outside_the_concurrency_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _serve(monkeypatch)
    flags = ["--token", "t", "--episodes", "100", "--depths", "1", "--concurrency", "4"]
    assert await pi_llm.main(flags) == 0
    ops = Counter(op for op, _ in server.sent)
    assert ops["namespace.register"] == ops["memory.set_from_messages"] == 100
    # One ask an episode in each round.
    assert ops["memory.ask"] == 200
    # A registration sent before its episode takes a slot is in flight beside
    # every other episode's: 100 at once, whatever the limit.
    assert {op: held for op, held in server.peak.items() if held > 4} == {}
    # The run uses its limit: the server did hold four requests together.
    assert server.peak["*"] == 4


async def test_an_unconfirmed_registration_is_a_named_broken_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Episode 0's registration is refused with a status the harness does not resend.
    server = _serve(
        monkeypatch,
        lambda op, body: (
            403 if op == "namespace.register" and body["namespace"].endswith("-e0") else None
        ),
    )
    out = tmp_path / "pi_llm.jsonl"
    kinds = ",".join(pi_llm.KINDS)
    flags = ["--token", "t", "--episodes", "2", "--depths", "2", "--kinds", kinds, "--gate"]
    # Half the run's items are broken: the gate is withheld and the run exits 3.
    assert await pi_llm.main([*flags, "--out", str(out)]) == 3
    rows = _questions_of(out)
    lost = [r for r in rows if r["ep"] == 0]
    ns = lost[0]["namespace"]
    # A write into it would make the server register it with its own defaults,
    # and the episode would be measured on settings the run did not ask for.
    assert [op for op, body in server.sent if body.get("namespace") == ns] == ["namespace.register"]
    # Each of its questions is a broken run of both arms.
    assert [(r["arm"], r["kind"]) for r in lost] == [
        (arm, kind) for arm in pi_llm.ARMS for kind in pi_llm.KINDS
    ]
    for row in lost:
        # The same fields as a refusal's `error`, so a reader takes `code` from any row.
        assert row["error"] == {"status": 0, "code": "namespace_not_registered"}
        assert row["label"] == "ERROR" and row["labels"] == ["ERROR"]
        assert (row["settled"], row["store"]) == (None, None)
    # Each arm's gate counts each of its questions as a broken run under that name.
    planned = pi_llm.planned_pairs(2, (2,), pi_llm.KINDS)
    named = dict.fromkeys([(0, 2, "current"), (0, 2, "asof")], "namespace_not_registered")
    header = _header_of(out)
    for arm, gate in (("at_once", header["gate_at_once"]), ("settled", header["gate"])):
        assert pi_llm.gate_receipts([r for r in rows if r["arm"] == arm], planned) == (named, named)
        assert gate["verdict"] == "withheld"
        assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"]
        assert gate["health_a"]["reasons"] == {"namespace_not_registered": 2}
    # The registered episode is written and asked, in both rounds.
    asked = [r["kind"] for r in rows if r["ep"] == 1 and "error" not in r]
    assert asked == [*pi_llm.KINDS, *pi_llm.KINDS]
    # A registration that landed before its refusal was read is still erased.
    op, erasure = server.sent[-1]
    assert op == "erasure.request" and ns in json.loads(erasure["scope_value"])["namespaces"]


async def test_a_registered_episode_writes_and_asks_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _serve(monkeypatch)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "2", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    # Between the health check and the run-end health read: the registration,
    # then the episode.
    assert [op for op, _ in server.sent[-2:]] == ["health", "erasure.request"]
    (op, registration), *episode = server.sent[1:-2]
    ns = registration["namespace"]
    assert op == "namespace.register"
    assert registration == bench_namespaces.register_body(
        "dev", ns, description="PI depth 2 episode 0"
    )
    alone: Calls = []

    async def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        alone.append((path.rsplit("/", 1)[-1], body))
        return {}

    args = pi_llm._parse([])
    written = await pi_llm.write_episode(post, ns, "dev", 0, 2, 1, args.kinds)
    for arm in pi_llm.ARMS:
        await pi_llm.ask_round(post, written, arm, args.credit, args.repeats)
    assert episode == alone
    # The writes of this server return no id: there is no status to read or wait for.
    assert [op for op, _ in episode] == ["memory.set_from_messages"] * 2 + ["memory.ask"] * 2
    assert _header_of(out)["settle"]["depths"] == [
        {"depth": 2, "namespaces": 0, "polls": 0, "seconds": None, "timed_out": 0}
    ]
    rows = _questions_of(out)
    assert [(r["arm"], r["settled"], r["store"]) for r in rows] == [
        ("at_once", None, None),
        ("settled", None, None),
    ]
    for row in rows:
        assert "error" not in row and (row["label"], row["abstain"]) == ("WRONG", True)


@pytest.mark.parametrize("limit", [1, 4])
async def test_a_refused_first_write_does_not_cascade(
    limit: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A server with room for as many requests as the run's limit: a write that
    # arrives while registrations take all of it is refused, and the harness
    # does not resend that refusal.
    def refuse(op: str, _body: dict[str, Any]) -> int | None:
        full = server.in_flight["namespace.register"] >= limit
        return 409 if op == "memory.set_from_messages" and full else None

    server = _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "100", "--depths", "1", "--concurrency", str(limit)]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 0
    # With every registration of the depth in flight at once, the first episode
    # to write is refused and frees its slot at once, so the next one writes
    # into the same registrations and is refused too, until they end.
    assert [body["namespace"] for _, body in server.refused] == []
    rows = _questions_of(out)
    assert len(rows) == 200 and [r["ep"] for r in rows if "error" in r] == []


_REAL_SLEEP = asyncio.sleep


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pauses the harness took between requests, in order. None is slept:
    each gives up one turn of the event loop."""
    taken: list[float] = []

    async def sleep(seconds: float) -> None:
        if seconds:
            taken.append(seconds)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return taken


def _coded(status: int, code: str, retryable: bool, **headers: str) -> httpx.Response:
    """The server's refusal: a JSON detail with the error's code and class, after
    a message long enough that a cut of the body's text loses them."""
    detail = {"message": "refused: " + "x" * 200, "code": code, "retryable": retryable}
    return httpx.Response(status, headers=headers, json={"detail": detail})


def _gate_of_run(out: Path) -> dict[str, Any]:
    gate: dict[str, Any] = json.loads(out.read_text().splitlines()[0])["gate"]
    return gate


async def test_a_write_answered_500_is_sent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    # `memory.set_from_messages` runs extraction and writes versions on every
    # call, and a 5xx may follow the write: a second request stores the session twice.
    server = _serve(
        monkeypatch,
        lambda op, _body: (
            _coded(500, "INTERNAL_ERROR", False) if op == "memory.set_from_messages" else None
        ),
    )
    out = tmp_path / "pi_llm.jsonl"
    kinds = ",".join(pi_llm.KINDS)
    flags = ["--token", "t", "--episodes", "1", "--depths", "2", "--kinds", kinds, "--gate"]
    # The run's only episode errored: no measurement was taken.
    assert await pi_llm.main([*flags, "--out", str(out)]) == 1
    assert [op for op, _ in server.sent] == [
        "health",
        "namespace.register",
        "memory.set_from_messages",
        "health",
        "erasure.request",
    ]
    assert waits == []
    # The episode is a broken run: each of its questions carries the refusal, in both arms.
    refusal = {"status": 500, "code": "INTERNAL_ERROR", "retryable": False}
    rows = _questions_of(out)
    assert [r["kind"] for r in rows] == [*pi_llm.KINDS, *pi_llm.KINDS]
    for row in rows:
        assert row["error"] == refusal and row["labels"] == ["ERROR"]
        assert row["repeats"] == [{"label": "ERROR", "error": refusal}]
    gate = _gate_of_run(out)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"] == {"INTERNAL_ERROR": 2}


async def test_a_refused_row_names_the_servers_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    def refuse(op: str, body: dict[str, Any]) -> httpx.Response | None:
        first = op == "memory.set_from_messages" and body["namespace"].endswith("-e0")
        return _coded(409, "SESSION_PROTECTION_REQUIRED", False) if first else None

    server = _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    kinds = ",".join(pi_llm.KINDS)
    flags = ["--token", "t", "--episodes", "2", "--depths", "2", "--kinds", kinds, "--gate"]
    # Half the run's items are broken: the gate is withheld and the run exits 3.
    assert await pi_llm.main([*flags, "--out", str(out)]) == 3
    rows = _questions_of(out)
    lost = [r for r in rows if r["ep"] == 0]
    ns = lost[0]["namespace"]
    # One request: the refusal is the answer, and the episode asks nothing.
    assert [op for op, body in server.sent if body.get("namespace") == ns] == [
        "namespace.register",
        "memory.set_from_messages",
    ]
    assert waits == []
    # The check stays on the measured path: no request claims a protected session.
    assert not any("x-loom-session-protection" in headers for headers in server.headers)
    # The row keeps the fields of the detail that say why, not a cut of the body's text.
    refusal = {"status": 409, "code": "SESSION_PROTECTION_REQUIRED", "retryable": False}
    assert [r["kind"] for r in lost] == [*pi_llm.KINDS, *pi_llm.KINDS]
    for row in lost:
        assert row["error"] == refusal and row["labels"] == ["ERROR"]
    # The receipt is the server's code, and the gate counts its broken runs under it.
    planned = pi_llm.planned_pairs(2, (2,), pi_llm.KINDS)
    named = dict.fromkeys([(0, 2, "current"), (0, 2, "asof")], "SESSION_PROTECTION_REQUIRED")
    settled = [r for r in rows if r["arm"] == "settled"]
    assert pi_llm.gate_receipts(settled, planned) == (named, named)
    gate = _gate_of_run(out)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"]
    assert gate["health_a"]["reasons"] == {"SESSION_PROTECTION_REQUIRED": 2}
    # The other episode is written and asked: a row with no refusal has no `error`.
    assert [r["kind"] for r in settled if r["ep"] == 1 and "error" not in r] == list(pi_llm.KINDS)


async def test_a_register_answered_429_or_503_is_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    refusals = [
        _coded(429, "RATE_LIMITED", True, **{"Retry-After": "7"}),
        _coded(503, "BACKEND_UNAVAILABLE", True),
    ]
    server = _serve(
        monkeypatch,
        lambda op, _body: refusals.pop(0) if op == "namespace.register" and refusals else None,
    )
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "1", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    # The rate limit is waited out as the server asked, the 503 for the first backoff.
    assert waits == [7.0, 0.5]
    assert [op for op, _ in server.sent] == [
        "health",
        *["namespace.register"] * 3,
        "memory.set_from_messages",
        *["memory.ask"] * 2,
        "health",
        "erasure.request",
    ]
    # The namespace is registered: its episode is written and asked in both rounds.
    for row in _questions_of(out):
        assert "error" not in row and row["labels"] == ["WRONG"]


async def test_an_ask_answered_503_is_resent_and_a_final_503_is_a_broken_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    # The first ask is answered on its second request and the second ask never;
    # both asks of the settled round are answered.
    statuses = [503, 200, 503, 503, 503, 503, 200, 200]

    def refuse(op: str, _body: dict[str, Any]) -> httpx.Response | None:
        if op != "memory.ask" or statuses.pop(0) == 200:
            return None
        return _coded(503, "BACKEND_UNAVAILABLE", True)

    server = _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "1", "--repeats", "2"]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 0
    # Four requests are the most an ask is sent, 0.5, 1 and 2 s apart.
    assert [op for op, _ in server.sent].count("memory.ask") == 8 and statuses == []
    assert waits == [0.5, 0.5, 1.0, 2.0]
    row, settled = _questions_of(out)
    assert settled["labels"] == ["WRONG", "WRONG"]
    answered, broken = row["repeats"]
    assert answered["label"] == "WRONG" and "error" not in answered
    refusal = {"status": 503, "code": "BACKEND_UNAVAILABLE", "retryable": True}
    assert broken == {"label": "ERROR", "error": refusal}
    # One repeat answered: the question has an answer and is no broken run.
    assert "error" not in row and row["labels"] == ["WRONG", "ERROR"]


async def test_a_transport_error_is_a_network_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    def refuse(op: str, body: dict[str, Any]) -> None:
        ns = body.get("namespace", "")
        if op == "memory.set_from_messages" and ns.endswith("-e0"):
            raise httpx.ReadTimeout("timed out")
        if op == "memory.ask" and ns.endswith("-e1"):
            raise httpx.ReadError("connection reset")

    server = _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "1", "--gate"]
    flags += ["--kinds", "current,current_2hop"]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 1
    # The shared helper propagates a transport error, and a write that timed out
    # may have landed: neither the write nor an ask is resent.
    sent = Counter((op, body["namespace"][-3:]) for op, body in server.sent if "namespace" in body)
    assert sent[("memory.set_from_messages", "-e0")] == 1 and sent[("memory.ask", "-e0")] == 0
    # Episode 1's two questions are each sent once in each round.
    assert sent[("memory.set_from_messages", "-e1")] == 2 and sent[("memory.ask", "-e1")] == 4
    assert waits == []
    rows = _questions_of(out)
    assert len(rows) == 8
    for row in rows:
        assert row["error"] == {"status": 0, "code": "NETWORK"}
    gate = _gate_of_run(out)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"] == {"NETWORK": 2}


async def test_a_reply_that_is_not_json_is_a_refusal_with_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    # A proxy's page in place of the server's reply: 502 for a write, 200 for an ask.
    def refuse(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op == "memory.set_from_messages" and body["namespace"].endswith("-e0"):
            return httpx.Response(502, text="<html>bad gateway</html>")
        if op == "memory.ask":
            return httpx.Response(200, text="<html>ok</html>")
        return None

    _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "1", "--gate"]
    flags += ["--kinds", "current,current_2hop"]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 1
    errors = {r["ep"]: r["error"] for r in _questions_of(out)}
    assert errors == {
        0: {"status": 502, "code": "", "retryable": None},
        1: {"status": 200, "code": "", "retryable": None},
    }
    # An answer with no code is counted under the receipt of an unnamed failure.
    gate = _gate_of_run(out)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"] == {"request_error": 2}


async def test_a_flapping_server_never_double_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    # Every other request after the health check is answered 503.
    turn = itertools.count()
    server = _serve(
        monkeypatch,
        lambda op, _body: (
            _coded(503, "OVERLOADED", True) if op != "health" and next(turn) % 2 else None
        ),
    )
    out = tmp_path / "pi_llm.jsonl"
    kinds = ",".join(pi_llm.KINDS)
    flags = ["--token", "t", "--episodes", "40", "--depths", "1,2,5", "--kinds", kinds, "--gate"]
    await pi_llm.main([*flags, "--concurrency", "4", "--out", str(out)])
    writes = Counter(
        (body["namespace"], body["session_id"])
        for op, body in server.sent
        if op == "memory.set_from_messages"
    )
    # No session of an episode reached the server twice, answered or refused.
    assert writes and set(writes.values()) == {1}
    refused = {body["namespace"] for op, body in server.refused if op == "memory.set_from_messages"}
    asked = {body["namespace"] for op, body in server.sent if op == "memory.ask"}
    # A refused write ends its episode: nothing is asked of a store that may hold half of it.
    assert refused and asked and not refused & asked
    header = _header_of(out)
    planned = pi_llm.planned_pairs(40, (1, 2, 5), pi_llm.KINDS)
    names = {"OVERLOADED", "namespace_not_registered"}
    for arm, gate in (("at_once", header["gate_at_once"]), ("settled", header["gate"])):
        rows = [r for r in _questions_of(out) if r["arm"] == arm]
        broken = [r for r in rows if "error" in r]
        assert {r["namespace"] for r in broken} >= refused and len(broken) < len(rows)
        # Every broken run has a receipt that names why.
        broken_a, broken_b = pi_llm.gate_receipts(rows, planned)
        assert len(broken_a) + len(broken_b) == len(broken)
        assert {*broken_a.values(), *broken_b.values()} <= names
        reasons = Counter(gate["health_a"]["reasons"])
        reasons.update(gate["health_b"]["reasons"])
        assert sum(reasons.values()) == len(broken) and set(reasons) <= names


async def test_a_repeat_keeps_the_deep_reads_fields() -> None:
    # Whether the raw source turns reached the prompt, and of which keys, is in
    # the reply alone: a repeat that drops it leaves the run's file unable to say.
    deep = {
        "depth": "raw",
        "deep_fired": True,
        "deep_reason": "temporal",
        "deep_keys": ["crumwald3_module"],
        "deep_chars": 412,
        "pool_facts": 5,
        "pool_chunks": 2,
        "when_evidence_turns": 3,
        "prompt_blocks": {"system": 210, "window": 96, "raw_turns": 103},
    }

    async def post(path: str, _body: dict[str, Any]) -> dict[str, Any]:
        return {"answer": "borealis-e3", **deep} if path == "/v1/memory.ask" else {}

    written = await pi_llm.write_episode(post, "ns", "dev", 3, 2)
    (row,) = await pi_llm.ask_round(post, written, "at_once")
    (repeat,) = row["repeats"]
    assert {field: repeat[field] for field in deep} == deep
    # The row's `depth` stays the episode's update count; the repeat's is the read's.
    assert (row["depth"], repeat["depth"]) == (2, "raw")


def _two_broken_two_wrong(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # Of ten questions: two get no answer, six are right and two are wrong.
    if ep < 2:
        return {"_err": _NO_CODE}
    return _gold(q, ep, depth) if ep < 8 else {"answer": "no module on record"}


async def test_the_table_prints_both_denominators(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Accuracy over the answered rows alone rises as rows break: a reader needs
    # the planned count and the accuracy over it beside it.
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--kinds", "current", "--depths", "1", "--episodes", "10", "--out", str(out)]
    assert await _finished(flags, _two_broken_two_wrong) == 0
    printed = capsys.readouterr().out
    head = next(line.split() for line in printed.splitlines() if line.startswith("depth"))
    assert head[:6] == ["depth", "arm", "kind", "answered", "accuracy", "acc_planned"]
    for arm in pi_llm.ARMS:
        (line,) = _table(printed, arm)
        # 6 of the 8 answered rows and 6 of the 10 planned rows hold the gold.
        assert line[:5] == ["1", "current", "8/10", "75.0%", "60.0%"] and line[-1] == "errs=2"
        row = pi_llm._row(1, [r for r in _questions_of(out) if r["arm"] == arm])
        assert (row["n"], row["planned"]) == (8, 10)
        assert (row["accuracy"], row["accuracy_planned"]) == (75.0, 60.0)
    # The header counts the same rows of both arms, the broken ones by receipt.
    treatment = _header_of(out)["treatment"]
    assert treatment["rows"] == {"planned": 20, "answered": 16, "broken": {"request_error": 4}}


def _deep_on_two_fact(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # A server that follows the bridge on every two-fact ask, reads the raw turns
    # on three of them in four and makes a second synthesis read on the fourth.
    if not q.kind.endswith("_2hop"):
        read = {"entity_followed": [], "depth": "excerpt", "when_evidence_turns": 0}
        return {**_gold(q, ep, depth), **read}
    return {
        **_gold(q, ep, depth),
        "entity_followed": [pi_llm.entity_of(ep)],
        "depth": "raw" if ep % 4 else "excerpt",
        "when_evidence_turns": 0 if ep % 4 else 2,
    }


async def test_the_header_reports_the_treatment_shares_per_kind(tmp_path: Path) -> None:
    # A delta between the kinds is the treatment's only where the treatment
    # ran: the header says on what share of each kind's asks it did.
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--kinds", "current,current_2hop", "--depths", "1,2", "--episodes", "20"]
    await _finished([*flags, "--out", str(out)], _deep_on_two_fact)
    treatment = _header_of(out)["treatment"]
    assert treatment["rows"] == {"planned": 160, "answered": 160, "broken": {}}
    # One entry per arm and kind, over both depths' answered asks.
    assert treatment["asks"] == [
        {
            "arm": arm,
            "kind": kind,
            "asks": 40,
            "entity_followed_pct": followed,
            "raw_depth_pct": raw,
            "second_synthesis_pct": second,
        }
        for arm in pi_llm.ARMS
        for kind, followed, raw, second in (
            ("current", 0.0, 0.0, 0.0),
            ("current_2hop", 100.0, 75.0, 25.0),
        )
    ]
    # A run whose every row broke has no ask to take a share of.
    await _finished([*flags, "--out", str(out)], lambda _q, _ep, _depth: {"_err": _NO_CODE})
    treatment = _header_of(out)["treatment"]
    assert treatment["rows"] == {"planned": 160, "answered": 0, "broken": {"request_error": 160}}
    assert [(entry["asks"], entry["raw_depth_pct"]) for entry in treatment["asks"]] == [
        (0, None)
    ] * 4


def _depth_on_even_episodes(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # Half the replies carry `depth`, and no reply carries the other two fields.
    return {**_gold(q, ep, depth), **({} if ep % 2 else {"depth": "raw"})}


async def test_a_share_is_over_the_asks_whose_reply_carried_the_field(tmp_path: Path) -> None:
    # A reply without a field measured nothing of it: counted as a 0, the header
    # would read "no raw read" for a server that never said.
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--kinds", "current", "--depths", "1,2", "--episodes", "20", "--out", str(out)]
    await _finished(flags, _depth_on_even_episodes)
    assert _header_of(out)["treatment"]["asks"] == [
        {
            "arm": arm,
            "kind": "current",
            "asks": 40,
            "entity_followed_pct": None,
            # Every one of the 20 asks that carried `depth` read the raw turns.
            "raw_depth_pct": 100.0,
            "second_synthesis_pct": None,
        }
        for arm in pi_llm.ARMS
    ]


def _written(key: str, version: int) -> dict[str, Any]:
    """One entry of a write reply's `written`, with fields a row does not keep."""
    return {
        "memory_key": key,
        "version": version,
        "memory_id": f"id-{key}-{version}",
        "conflict_verdict": "new",
        "peers": [],
    }


async def test_the_header_counts_cache_replays_from_the_write_replies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The extraction of a session text the server has read before is replayed
    # from the exact-prompt cache: the bridge and update 0 at depth 2, once
    # depth 1 wrote them.
    seen: set[str] = set()

    def reply(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op == "memory.statuses":
            # Every row reads as retired: no namespace waits to settle.
            retired = [{"memory_id": row, "status": "superseded"} for row in body["memory_ids"]]
            return httpx.Response(200, json={"rows": retired})
        if op != "memory.set_from_messages":
            return None
        text = body["messages"][0]["content"]
        replayed = text in seen
        seen.add(text)
        return httpx.Response(
            200,
            json={
                "written": [_written(body["session_id"], 1)],
                "llm_cache_hits": int(replayed),
                "llm_cache_misses": int(not replayed),
                "tokens_in": 0 if replayed else 900,
                "tokens_out": 0 if replayed else 40,
            },
        )

    _serve(monkeypatch, reply)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "1,2", "--out", str(out)]
    assert await pi_llm.main([*flags, "--kinds", "current,current_2hop"]) == 0
    # Two writes an episode at depth 1 and three at depth 2, two of them replays.
    # An episode's writes are on each of its rows, in both arms, and are counted once.
    assert _header_of(out)["treatment"]["extraction_cache"] == {
        "writes": 10,
        "hits": 4,
        "misses": 6,
        "replayed_pct": 40.0,
    }
    rows = _questions_of(out)
    assert len(rows) == 16
    for row in rows:
        ep, depth = row["ep"], row["depth"]
        sessions = [f"ep{ep}-bridge", *(f"ep{ep}-s{k}" for k in range(depth))]
        assert [write["session_id"] for write in row["writes"]] == sessions
        for write in row["writes"]:
            session = write["session_id"]
            replayed = depth == 2 and not session.endswith("-s1")
            # The key, version and id of each fact, and the reply's own counts.
            assert write == {
                "session_id": session,
                "written": [{"memory_key": session, "version": 1, "memory_id": f"id-{session}-1"}],
                "llm_cache_hits": int(replayed),
                "llm_cache_misses": int(not replayed),
                "tokens_in": 0 if replayed else 900,
                "tokens_out": 0 if replayed else 40,
            }
    # An as-of question starts at depth 2, so this run's depth 1 asks nothing:
    # its episodes write nothing, and no completion enters the cache unrecorded.
    seen.clear()
    server = _serve(monkeypatch, reply)
    assert await pi_llm.main([*flags, "--kinds", "asof"]) == 0
    writes = [body for op, body in server.sent if op == "memory.set_from_messages"]
    assert len(writes) == 4 and all("-d2-" in body["namespace"] for body in writes)
    # Every write the run sent is one the header counts.
    assert _header_of(out)["treatment"]["extraction_cache"] == {
        "writes": 4,
        "hits": 0,
        "misses": 4,
        "replayed_pct": 0.0,
    }


async def test_a_broken_episode_keeps_the_writes_that_were_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second write is refused: the first one's completion was still made.
    def reply(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op != "memory.set_from_messages":
            return None
        if body["session_id"].endswith("-s1"):
            return _coded(409, "SESSION_PROTECTION_REQUIRED", False)
        return httpx.Response(200, json={"llm_cache_hits": 0, "llm_cache_misses": 1})

    _serve(monkeypatch, reply)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "2", "--out", str(out)]
    assert await pi_llm.main(flags) == 1
    for row in _questions_of(out):
        assert row["error"]["code"] == "SESSION_PROTECTION_REQUIRED"
        assert [write["session_id"] for write in row["writes"]] == ["ep0-s0"]
    cache = _header_of(out)["treatment"]["extraction_cache"]
    assert cache == {"writes": 1, "hits": 0, "misses": 1, "replayed_pct": 0.0}
    # A server that reports no count has none to add up: null, not the 0 and 0
    # of a run whose writes went around the cache.
    _serve(monkeypatch)
    assert await pi_llm.main(flags) == 0
    cache = _header_of(out)["treatment"]["extraction_cache"]
    assert cache == {"writes": 2, "hits": None, "misses": None, "replayed_pct": None}

    # The counts are over the writes whose reply carried them: here the second.
    def counted_on_the_second(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op != "memory.set_from_messages" or not body["session_id"].endswith("-s1"):
            return None
        return httpx.Response(200, json={"llm_cache_hits": 1, "llm_cache_misses": 0})

    _serve(monkeypatch, counted_on_the_second)
    assert await pi_llm.main(flags) == 0
    cache = _header_of(out)["treatment"]["extraction_cache"]
    assert cache == {"writes": 2, "hits": 1, "misses": 0, "replayed_pct": 100.0}


_EVENTS = {
    "agent_events": {
        "queued": 0,
        "dropped_queue_full": 0,
        "dropped_flush_failed": 3,
        "dropped_batch_repeat": 0,
        "batch_repeats": 1,
    },
    "stream": {"queued": 0, "dropped": {}},
    "audit": {"dropped": 0, "by_event_type": {}},
}


async def test_the_header_holds_the_servers_drop_counters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A ledger row the server dropped reads as a request that was never made:
    # the counters are the only record of the difference.
    def reply(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if (op, body) != ("health", {"include": "events"}):
            return None
        return httpx.Response(200, json={"ch_ok": True, "events": _EVENTS})

    server = _serve(monkeypatch, reply)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "1", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    assert _header_of(out)["treatment"]["server_drops"] == _EVENTS
    assert "server_drops" not in capsys.readouterr().err
    # Read once, when the run ends: after the settled round's ask and before the erasure.
    assert [op for op, _ in server.sent] == [
        "health",
        "namespace.register",
        "memory.set_from_messages",
        *["memory.ask"] * 2,
        "health",
        "erasure.request",
    ]
    assert [body for op, body in server.sent if op == "health"] == [{}, {"include": "events"}]
    # The read is the header's: a run that writes no file does not make it.
    server = _serve(monkeypatch, reply)
    assert await pi_llm.main(flags[:-2]) == 0
    assert [body for op, body in server.sent if op == "health"] == [{}]


@pytest.mark.parametrize("answer", ["transport error", "not json", "no events block"])
async def test_an_unanswered_health_read_leaves_null(
    answer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def reply(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if (op, body) != ("health", {"include": "events"}):
            return None
        if answer == "transport error":
            raise httpx.ConnectError("connection refused")
        if answer == "not json":
            return httpx.Response(502, text="<html>bad gateway</html>")
        return httpx.Response(200, json={"ch_ok": True})

    _serve(monkeypatch, reply)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "20", "--depths", "1,2"]
    flags += ["--kinds", "current,current_2hop", "--gate", "--gate-min-delta", "-4"]
    # Both arms are wrong on every item, so the interval is the point 0: the gate
    # passes, and the missing counters change neither the verdict nor the code.
    assert await pi_llm.main([*flags, "--out", str(out)]) == 0
    header = _header_of(out)
    assert header["treatment"]["server_drops"] is None
    assert header["gate"]["verdict"] == "pass"
    assert "server_drops" in capsys.readouterr().err


async def test_no_llm_cache_sends_the_flag_on_writes_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "2", "--out", str(out)]
    server = _serve(monkeypatch)
    assert await pi_llm.main([*flags, "--no-llm-cache"]) == 0
    writes = [body for op, body in server.sent if op == "memory.set_from_messages"]
    assert len(writes) == 4 and [body["llm_cache"] for body in writes] == [False] * 4
    # The flag is the extraction's: an ask keeps its own cache rule, and no
    # other request carries the field.
    others = [body for op, body in server.sent if op != "memory.set_from_messages"]
    assert others and not any("llm_cache" in body for body in others)
    assert _header_of(out)["flags"]["no_llm_cache"] is True
    # Without the flag no write names the cache: the server's policy decides.
    server = _serve(monkeypatch)
    assert await pi_llm.main(flags) == 0
    assert not any("llm_cache" in body for _, body in server.sent)
    assert _header_of(out)["flags"]["no_llm_cache"] is False


def _stored(namespace: str, session_id: str) -> str:
    """The id a scripted store gives the row a session wrote."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{session_id}"))


def _store(retired: Callable[[str, int], bool] = lambda _ns, _read: True) -> Answer:
    """A scripted store behind `_Server`: a write stores one row under its own
    id, and `memory.statuses` reads a namespace's update rows. The n-th read
    of namespace `ns` finds each earlier update's row superseded behind the
    next update when `retired(ns, n)`, and active otherwise; the newest
    update's row is always active."""
    chains: dict[str, list[str]] = {}
    reads: Counter[str] = Counter()

    def answer(op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        ns = body.get("namespace", "")
        if op == "memory.set_from_messages":
            session = body["session_id"]
            if not session.endswith("-bridge"):
                chains.setdefault(ns, []).append(_stored(ns, session))
            written = {"memory_key": session, "version": 1, "memory_id": _stored(ns, session)}
            return {"written": [written]}
        if op == "memory.statuses":
            reads[ns] += 1
            chain = chains[ns]
            behind = dict(zip(chain, chain[1:], strict=False)) if retired(ns, reads[ns]) else {}
            return {
                "rows": [
                    {
                        "memory_id": row,
                        "status": "superseded" if row in behind else "active",
                        "superseded_by": behind.get(row, ""),
                    }
                    for row in body["memory_ids"]
                ]
            }
        return None

    return answer


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The run's clock: a pause the harness takes moves it and is not slept."""
    clock = ManualClock()

    async def sleep(seconds: float) -> None:
        if seconds:
            clock.sleep(seconds)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    # A harness with no clock seam still runs to the test's assertions.
    monkeypatch.setattr(pi_llm, "_monotonic", clock.monotonic, raising=False)
    return clock


_ALL_KINDS = ["--kinds", ",".join(pi_llm.KINDS)]


async def test_each_question_is_asked_in_both_arms_on_one_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    # A run that asks once, right after the last write, measures a store the
    # conflict resolver has not judged: it has no row asked on a settled store.
    server = _serve(monkeypatch, answer=_store())
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "3", "--depths", "1,2", *_ALL_KINDS]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 0
    planned = [
        (ep, depth, q.kind)
        for depth in (1, 2)
        for ep in range(3)
        for q in pi_llm.questions(ep, depth, pi_llm.KINDS)
    ]
    rows = _questions_of(out)
    asked = Counter((r["arm"], r["ep"], r["depth"], r["kind"]) for r in rows)
    assert asked == Counter((arm, *question) for arm in pi_llm.ARMS for question in planned)
    assert pi_llm.ARMS == ("at_once", "settled")
    # Both rounds read one ingest: no session of an episode is written twice.
    writes = Counter(
        (body["namespace"], body["session_id"])
        for op, body in server.sent
        if op == "memory.set_from_messages"
    )
    assert len(writes) == 3 * (2 + 3) and set(writes.values()) == {1}
    assert Counter(op for op, _ in server.sent)["memory.ask"] == 2 * len(planned)
    # A question's two rows carry the same writes.
    by_question: dict[tuple[int, int, str], list[Any]] = {}
    for row in rows:
        by_question.setdefault((row["ep"], row["depth"], row["kind"]), []).append(row["writes"])
    assert all(first == second for first, second in by_question.values())
    assert _header_of(out)["treatment"]["rows"]["planned"] == 2 * len(planned)


async def test_the_settled_round_waits_for_the_statuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    # Reads 1 and 2 of the namespace are the at-once round's; the third poll
    # after them is the first read that finds update 0 retired.
    server = _serve(monkeypatch, answer=_store(lambda _ns, read: read >= 5))
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "2", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    assert [op for op, _ in server.sent] == [
        "health",
        "namespace.register",
        *["memory.set_from_messages"] * 2,
        # The at-once round, between its two reads of the store.
        *["memory.statuses", "memory.ask", "memory.statuses"],
        # Three polls, 5 s apart: the third reads the namespace as settled.
        *["memory.statuses"] * 3,
        # The settled round, asked only then.
        *["memory.statuses", "memory.ask", "memory.statuses"],
        "health",
        "erasure.request",
    ]
    assert clock.sleeps == [5.0, 5.0]
    # Every read names the rows the update writes returned, in the run's namespace.
    ns = server.sent[1][1]["namespace"]
    ids = [_stored(ns, "ep0-s0"), _stored(ns, "ep0-s1")]
    reads = [body for op, body in server.sent if op == "memory.statuses"]
    assert reads == [{"org": "dev", "namespace": ns, "memory_ids": ids}] * 7
    at_once, settled = _questions_of(out)
    assert (at_once["arm"], at_once["settled"]) == ("at_once", False)
    assert at_once["store"] == {
        "earlier": {"active": 1},
        "newest": {"active": 1},
        "wrong_retirements": 0,
        "reads_agree": True,
    }
    # `settled` is what the read before the round said, with the state it read.
    assert (settled["arm"], settled["settled"]) == ("settled", True)
    assert settled["store"] == {
        "earlier": {"superseded": 1},
        "newest": {"active": 1},
        "wrong_retirements": 0,
        "reads_agree": True,
    }
    assert _header_of(out)["settle"]["depths"] == [
        {"depth": 2, "namespaces": 1, "polls": 3, "seconds": 10.0, "timed_out": 0}
    ]


def _episode_of(namespace: str) -> int:
    return int(namespace.rsplit("-e", 1)[1])


async def test_a_namespace_that_never_settles_is_asked_at_the_timeout_and_flagged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Episode 1's update 0 is retired at the first read; episode 0's never is,
    # and its asks are answered with that stale value.
    store = _store(lambda ns, _read: _episode_of(ns) == 1)

    def answer(op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        if op != "memory.ask":
            return store(op, body)
        ep = _episode_of(body["namespace"])
        return {"answer": pi_llm._val(ep, ep)}

    server = _serve(monkeypatch, answer=answer)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "2", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    # A poll every 5 s until 600 s after the depth's last write, then the round.
    assert clock.sleeps == [5.0] * 120
    assert _header_of(out)["settle"]["depths"] == [
        {"depth": 2, "namespaces": 2, "polls": 121, "seconds": 600.0, "timed_out": 1}
    ]
    reads = Counter(
        _episode_of(body["namespace"]) for op, body in server.sent if op == "memory.statuses"
    )
    # Two reads a round and the polls: the settled namespace is polled once.
    assert reads == {0: 2 + 121 + 2, 1: 2 + 1 + 2}
    # The unsettled namespace is asked again only after its last poll.
    unsettled = [
        op
        for op, body in server.sent
        if op.startswith("memory.") and _episode_of(body["namespace"]) == 0
    ]
    a_round = ["memory.statuses", "memory.ask", "memory.statuses"]
    assert unsettled == [
        *["memory.set_from_messages"] * 2,
        *a_round,
        *["memory.statuses"] * 121,
        *a_round,
    ]
    rows = {(r["arm"], r["ep"]): r for r in _questions_of(out)}
    # The row says what the read before its round found, not that a timer ran out.
    assert rows[("settled", 0)]["settled"] is False
    assert rows[("settled", 0)]["store"]["earlier"] == {"active": 1}
    assert rows[("settled", 1)]["settled"] is True
    assert (rows[("settled", 0)]["has_stale"], rows[("settled", 1)]["has_gold"]) == (True, True)
    # The arm's accuracy over all its rows, and over the rows asked on a settled store.
    (line,) = _table(capsys.readouterr().out, "settled")
    assert (line[3], line[-3], line[-2]) == ("50.0%", "1/2", "100.0%")
    row = pi_llm._row(2, [rows[("settled", 0)], rows[("settled", 1)]], "current", "settled")
    assert (row["accuracy"], row["settled_rows"], row["accuracy_settled"]) == (50.0, 1, 100.0)
    arm = _header_of(out)["arms"]["settled"]
    assert (arm["rows"], arm["settled_rows"], arm["settled_pct"]) == (2, 1, 50.0)
    assert (arm["stale_rate_pct"], arm["earlier"]) == (50.0, {"active": 1, "superseded": 1})


async def _order_asked(ep: int) -> list[str]:
    """The kinds of episode `ep`'s four questions at depth 2, in the order a
    round sends them; both rounds send one order."""
    sent: list[tuple[str, str | None]] = []

    async def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path == "/v1/memory.ask":
            sent.append((body["query"], body.get("as_of")))
        return {}

    written = await pi_llm.write_episode(post, "ns", "dev", ep, 2, 1, pi_llm.KINDS)
    for arm in pi_llm.ARMS:
        rows = await pi_llm.ask_round(post, written, arm)
        # The rows stay in the order of the kinds, whatever the order asked.
        assert [r["kind"] for r in rows] == list(pi_llm.KINDS)
    assert sent[:4] == sent[4:]
    kinds = {(q.text, q.as_of): q.kind for q in written.asked}
    return [kinds[question] for question in sent[:4]]


async def test_the_two_fact_question_is_asked_first_on_odd_episodes() -> None:
    # Asked always second, the two-fact question meets a store the resolver
    # had longer to revise: the pair's delta would hold that wait.
    assert await _order_asked(0) == ["current", "current_2hop", "asof", "asof_2hop"]
    assert await _order_asked(1) == ["current_2hop", "current", "asof_2hop", "asof"]
    for ep in range(EPISODES):
        order = await _order_asked(ep)
        for one_fact in ("current", "asof"):
            first = order.index(f"{one_fact}_2hop") < order.index(one_fact)
            assert first == bool(ep % 2)


async def test_the_as_of_pair_is_asked_first_on_alternate_pairs_of_episodes() -> None:
    assert await _order_asked(2) == ["asof", "asof_2hop", "current", "current_2hop"]
    assert await _order_asked(3) == ["asof_2hop", "asof", "current_2hop", "current"]
    orders = Counter([tuple(await _order_asked(ep)) for ep in range(EPISODES)])
    # Four orders, each on a quarter of the episodes: every kind is asked
    # first, second, third and last equally often.
    assert len(orders) == 4 and set(orders.values()) == {EPISODES // 4}
    for ep in range(EPISODES):
        order = await _order_asked(ep)
        assert (order.index("asof") < order.index("current")) == bool((ep // 2) % 2)
    # A kind asked without its twin keeps its place among the kinds asked.
    lone = pi_llm.questions(3, 2, ["current", "asof"])
    assert [q.kind for q in pi_llm.ask_order(3, lone)] == ["asof", "current"]


async def test_the_exit_code_follows_the_settled_arm_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: set[tuple[str, int, int]] = set()

    def wrong_in(arm: str) -> Reply:
        # Every two-fact answer of one round is wrong: the first ask of a
        # question is its at-once ask, the second its settled ask.
        def reply(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
            at_once = (q.kind, ep, depth) not in asked
            asked.add((q.kind, ep, depth))
            wrong = at_once == (arm == "at_once")
            return _two_fact_wrong(q, ep, depth) if wrong else _gold(q, ep, depth)

        return reply

    out = tmp_path / "pi_llm.jsonl"
    flags = [*_PAIRED, "--gate", "--gate-min-delta", "-4", "--out", str(out)]
    # The at-once gate fails and the settled gate passes: the run passes.
    assert await _finished(flags, wrong_in("at_once")) == 0
    captured = capsys.readouterr()
    assert "the gate reads" not in captured.err
    at_once = captured.out.index("the at_once arm (descriptive: sets no exit code)")
    settled = captured.out.index("the settled arm (gating: the exit code follows it)")
    assert at_once < captured.out.index("VERDICT FAIL") < settled
    assert settled < captured.out.index("VERDICT PASS")
    header = _header_of(out)
    assert header["gating_arm"] == "settled"
    assert (header["gate_at_once"]["verdict"], header["gate"]["verdict"]) == ("fail", "pass")
    # Forty of the eighty questions are right only on the settled store.
    between = header["settled_minus_at_once"]
    assert (between["n"], between["delta_pp"]) == (80, 50.0)
    assert (between["wins"], between["ties"], between["losses"]) == (40, 40, 0)
    # The other way round the run fails, whatever the at-once arm reads.
    asked.clear()
    assert await _finished(flags, wrong_in("settled")) == 1
    assert "the gate reads fail" in capsys.readouterr().err
    header = _header_of(out)
    assert (header["gate_at_once"]["verdict"], header["gate"]["verdict"]) == ("pass", "fail")
    # The run names the gating arm before it writes anything.
    await pi_llm.main([*_DRY, "--gate", "--gate-min-delta", "-4"])
    assert capsys.readouterr().out.startswith("gating comparison: the settled arm's")


def _status(row: str, status: str, behind: str = "") -> dict[str, Any]:
    return {"memory_id": row, "status": status, "superseded_by": behind}


async def test_a_row_retired_behind_another_chain_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    chain = [["a"], ["b"], ["c"]]
    state = pi_llm.store_state(
        chain,
        [_status("a", "superseded", "c"), _status("b", "superseded", "c"), _status("c", "active")],
    )
    assert state == {
        "earlier": {"superseded": 2},
        "newest": {"active": 1},
        "settled": True,
        "wrong_retirements": 0,
    }
    # Retired behind a row of no update of the chain, behind an earlier update,
    # and behind itself: each is a wrong retirement of a row that reads retired.
    for row, behind in (("a", "x"), ("b", "a"), ("b", "b")):
        rows = [_status("a", "superseded", "b"), _status("b", "superseded", "c")]
        rows[chain.index([row])] = _status(row, "superseded", behind)
        state = pi_llm.store_state(chain, [*rows, _status("c", "active")])
        assert (state["settled"], state["wrong_retirements"]) == (True, 1), (row, behind)
    # The newest row's status is counted and not required; a tombstoned earlier
    # row is retired, and one retired behind no named row is not counted.
    state = pi_llm.store_state(
        chain,
        [_status("a", "deleted"), _status("b", "superseded"), _status("c", "conflicted", "x")],
    )
    assert state == {
        "earlier": {"deleted": 1, "superseded": 1},
        "newest": {"conflicted": 1},
        "settled": True,
        "wrong_retirements": 0,
    }
    # An earlier row the reply leaves out is not known to be retired.
    state = pi_llm.store_state(chain, [_status("b", "superseded", "c"), _status("c", "active")])
    assert (state["earlier"], state["settled"]) == ({"absent": 1, "superseded": 1}, False)
    # One update has no earlier row: it is settled at the first read.
    assert pi_llm.store_state([["a"]], [_status("a", "active")])["settled"] is True

    # A run whose update 0 is retired behind the ownership fact's row.
    store = _store()

    def answer(op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        reply = store(op, body)
        if reply and op == "memory.statuses":
            reply["rows"][0]["superseded_by"] = _stored(body["namespace"], "ep0-bridge")
        return reply

    _serve(monkeypatch, answer=answer)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "2", "--kinds", "current,current_2hop"]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 0
    rows = _questions_of(out)
    assert [(r["settled"], r["store"]["wrong_retirements"]) for r in rows] == [(True, 1)] * 4
    # The row is counted once, not once per question and round that read it.
    assert _header_of(out)["settle"]["wrong_retirements"] == 1
    assert "1 row(s) retired behind a row that is no later update" in capsys.readouterr().out


async def test_every_poll_is_inside_the_limit(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    # Every namespace of the depth is polled at once: a poll sent outside a
    # slot puts all of them in flight together.
    server = _serve(monkeypatch, answer=_store(lambda _ns, read: read >= 5))
    flags = ["--token", "t", "--episodes", "40", "--depths", "2", "--concurrency", "4"]
    assert await pi_llm.main(flags) == 0
    ops = Counter(op for op, _ in server.sent)
    # Two reads in each round and three polls, for each of the 40 namespaces.
    assert ops["memory.statuses"] == 40 * (2 + 3 + 2) and ops["memory.ask"] == 80
    assert {op: held for op, held in server.peak.items() if held > 4} == {}
    assert server.peak["memory.statuses"] == server.peak["*"] == 4


async def test_a_statuses_read_that_fails_is_retried_and_never_reads_as_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    # The store is settled from the first read. An odd episode's status read
    # is always answered 503; an even episode's, on every other request.
    requests: Counter[str] = Counter()

    def refuse(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op != "memory.statuses":
            return None
        ns = body["namespace"]
        requests[ns] += 1
        down = _episode_of(ns) % 2 or requests[ns] % 2
        return _coded(503, "BACKEND_UNAVAILABLE", True) if down else None

    server = _serve(monkeypatch, refuse, _store())
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "4", "--depths", "2", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    rows = _questions_of(out)
    assert len(rows) == 8
    for row in rows:
        if row["ep"] % 2:
            # No read of the namespace answered: nothing says it is settled.
            assert (row["settled"], row["store"]) == (None, None)
        else:
            # Each of its reads was answered on the second request.
            assert row["settled"] is True and row["store"]["earlier"] == {"superseded": 1}
        # The round runs either way: the question is asked and answered.
        assert "error" not in row and row["labels"] == ["WRONG"]
    (depth,) = _header_of(out)["settle"]["depths"]
    assert (depth["namespaces"], depth["timed_out"]) == (4, 2) and depth["seconds"] >= 600.0
    # A failed read is four requests; a namespace is polled until its own
    # read says settled, and the unanswered ones until the timeout.
    refused = Counter(_episode_of(body["namespace"]) for _, body in server.refused)
    sent = Counter(
        _episode_of(body["namespace"]) for op, body in server.sent if op == "memory.statuses"
    )
    # Two reads in each round and one poll, each answered on its second request.
    assert (sent[0], refused[0]) == (sent[2], refused[2]) == (10, 5)
    # Two reads in each round and every poll, none answered.
    assert sent[1] == refused[1] == sent[3] == refused[3] == 4 * (depth["polls"] + 4)
    asked = Counter(
        _episode_of(body["namespace"]) for op, body in server.sent if op == "memory.ask"
    )
    assert asked == {0: 2, 1: 2, 2: 2, 3: 2}
