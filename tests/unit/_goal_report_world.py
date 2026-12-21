"""A measured-goal report's stored records, synthetic and held in memory: `world()` is the
fixture committed under bench/fixtures/goal_report/, `replay_world` builds guarded main
cohorts to a recipe, and `write` puts a world on disk through the records contract's
writers with a manifest that pins every file.

    PYTHONPATH=$PWD .venv/bin/python -m tests.unit._goal_report_world bench/fixtures/goal_report

rewrites the committed inputs; the expected report is the command's own output.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import random
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bench.goal_records import RUN_FILES, LedgerRow, Proof, Row, write_jsonl, write_proofs
from bench.trace_decompose import COMPONENTS, QuestionRecord

FIXTURE = Path(__file__).resolve().parents[2] / "bench" / "fixtures" / "goal_report"
STEP_AT = "2026-03-20T00:00:00Z"
WINDOW = ("2026-03-02T00:00:00Z", "2026-03-15T23:59:59Z")
TRIALS = 3


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


LISTING = sha("listing: context")
PER_SYSTEM = {
    "tickets_search": {"system": "tickets", "kind": "read"},
    "wiki_search": {"system": "wiki", "kind": "read"},
    "metrics_query": {"system": "metrics", "kind": "read"},
}


@dataclasses.dataclass(frozen=True)
class ArmShape:
    """How an arm's trial differs from a question's base figures."""

    tokens: float  # a multiple of the question's base tokens
    time: float  # a multiple of its base time to answer
    calls: int = 3  # model calls; tool calls are one more, over calls - 1 turns
    definitions: int = 900  # tool definition tokens per model call
    offered: int = 9  # tools offered per model request
    upstream: int = 0  # per-system calls
    loom_usd: float = 0.0  # the trial's ledger rows' upstream cost


A0 = ArmShape(tokens=1.0, time=1.0, calls=5, definitions=3000, offered=40, upstream=6)
A5 = ArmShape(tokens=0.75, time=0.9, calls=4, definitions=1200, offered=12, upstream=5)
B = ArmShape(tokens=0.55, time=0.7, loom_usd=0.0004)
SHAPES: Mapping[str, ArmShape] = {"a0": A0, "a5": A5, "b": B}
# The levers' arms against a B of `B`'s shape: snippets off leave more tool results, rank
# off takes more turns, fan-out off waits longer on the critical path.
ABLATIONS: Mapping[str, ArmShape] = {
    "b_snippet": dataclasses.replace(B, tokens=0.8),
    "b_rank": dataclasses.replace(B, calls=5),
    "b_fanout": dataclasses.replace(B, time=1.0),
}


@dataclasses.dataclass
class World:
    """Every record one report reads, as data: the manifest's optional parts are None
    when absent."""

    step: dict[str, Any]
    plan: dict[str, Any]
    rows: list[Row]
    aa_rows: list[Row]
    proofs: list[Proof]
    calibration: dict[str, Any] | None
    ledger: list[LedgerRow]
    components: dict[str, Any]
    held_back: dict[str, Any]  # cohort -> {"arms": {arm: question cohort}} or {"cannot_split"}
    questions: list[QuestionRecord]  # the held-back window's units
    baseline: dict[str, Any] | None
    exceptions: list[dict[str, Any]]
    cutovers: list[dict[str, Any]]
    worker_cost: dict[str, Any] | None
    live_legs: dict[str, Any] | None
    stale_hits: dict[str, Any] | None
    replay_classes: dict[str, Any] | None
    rollup: dict[str, Any] | None

    def section(self, cohort: str) -> dict[str, Any]:
        """The cohort's components.json section."""
        return self.components["cohorts"][cohort]  # type: ignore[no-any-return]

    def set_proof(self, cohort: str, arm: str, **changes: Any) -> None:
        self.proofs = [
            dataclasses.replace(p, **changes) if (p.cohort, p.arm) == (cohort, arm) else p
            for p in self.proofs
        ]

    def change_rows(self, keep: Callable[[Row], bool], **changes: Any) -> None:
        """The rows `keep` selects take `changes`."""
        self.rows = [dataclasses.replace(r, **changes) if keep(r) else r for r in self.rows]


# ---------------------------------------------------------------- rows and proofs


def rows(
    cohort: str,
    shapes: Mapping[str, ArmShape],
    n: int,
    *,
    seed: int,
    broken: Iterable[int] = (),
    wrong: Iterable[int] = (),
) -> list[Row]:
    """Three trials of `n` questions per arm, three questions to a cluster. Question i
    has seeded base tokens, time and correctness; each arm scales the figures by its
    shape with a small trial jitter, and a trial's label flips with chance 0.05. Arm b
    breaks on the `broken` questions and answers the `wrong` ones wrongly."""
    rng = random.Random(seed)
    prefix = cohort.removeprefix("cohort-")
    base = [
        (rng.randint(8000, 16000), rng.randint(6000, 12000), rng.random() < 0.85) for _ in range(n)
    ]
    broken, wrong = set(broken), set(wrong)
    out = []
    for arm, shape in shapes.items():
        loom = arm.startswith("b") or arm == "aa"
        for i, (tokens, time, correct) in enumerate(base):
            for trial in range(TRIALS):
                total = round(tokens * shape.tokens * (1 + rng.uniform(-0.08, 0.08)))
                answer = round(time * shape.time * (1 + rng.uniform(-0.08, 0.08)))
                label = "CORRECT" if correct != (rng.random() < 0.05) else "WRONG"
                is_broken = arm == "b" and i in broken
                if arm == "b" and i in wrong:
                    label = "WRONG"
                parts = {
                    k: round(total * share)
                    for k, share in (("uncached", 0.6), ("write", 0.05), ("read", 0.3))
                }
                out.append(
                    Row(
                        arm=arm,
                        cohort=cohort,
                        case_id=f"{prefix}-{i:03d}",
                        cluster=f"{prefix}-c{i // 3:03d}",
                        trial=trial,
                        status="broken" if is_broken else "ok",
                        broken_reason="loom_unreachable" if is_broken else "",
                        stratum="lookup" if i % 2 else "synthesis",
                        hop="linked_multi" if i % 7 == 3 else "multi" if i % 5 == 4 else "single",
                        tokens_uncached=parts["uncached"],
                        tokens_cache_write=parts["write"],
                        tokens_cache_read=parts["read"],
                        tokens_output=total - sum(parts.values()),
                        tokens_basis="measured",
                        tokens_by_part={
                            "definitions": shape.definitions * shape.calls,
                            "tool_results": round(total * 0.3),
                            "history": round(total * 0.2),
                            "output": total - sum(parts.values()),
                        },
                        definitions_count=shape.offered,
                        definitions_basis="exact",
                        model_calls=shape.calls,
                        tool_calls=shape.calls + 1,
                        tool_turns=shape.calls - 1,
                        first_evidence_ms=round(answer * rng.uniform(0.3, 0.5)),
                        first_evidence_basis="gold",
                        answer_ms=answer,
                        tool_time_critical_ms=round(answer * 0.3),
                        upstream_calls=shape.upstream,
                        model_cost_usd=round(total * 3e-6, 6),
                        model_cost_basis="measured",
                        loom_cost_usd=shape.loom_usd,
                        label="" if is_broken else label,
                        gold_in_reach=True,
                        selection_error=rng.random() < (0.1 if loom else 0.15),
                        guard_refused=False,
                        listing_sha256=LISTING if loom else "",
                    )
                )
    return out


def proof(cohort: str, arm: str, arm_rows: Sequence[Row], **changes: Any) -> Proof:
    """A passing proof of the arm's rows: their broken questions, and B's listing."""
    loom = arm.startswith("b") or arm == "aa"
    return dataclasses.replace(
        Proof(
            cohort=cohort,
            arm=arm,
            proved=True,
            trials=len(arm_rows),
            calls=sum(r.tool_calls for r in arm_rows) if loom else 0,
            failures=(),
            failures_total=0,
            counted_apart={},
            broken={r.case_id: r.broken_reason for r in arm_rows if r.status == "broken"},
            programmatic_trials=0,
            listing_sha256=LISTING if loom else "",
        ),
        **changes,
    )


def proofs_of(all_rows: Sequence[Row]) -> list[Proof]:
    groups: dict[tuple[str, str], list[Row]] = {}
    for r in all_rows:
        groups.setdefault((r.cohort, r.arm), []).append(r)
    return [proof(c, a, rs) for (c, a), rs in sorted(groups.items())]


# ---------------------------------------------------------------- plan and decomposition


def cohort_plan(units: int, *, guarded: bool = True, can_split: bool = False) -> dict[str, Any]:
    """One cohort of the plan, in the shape `bench/read_surface.py plan` writes."""
    b_tools = ["mcp__loom__search", "mcp__loom__fetch", "tickets_comment"]
    return {
        "unit": "turn",
        "listing": "context",
        "guarded": guarded,
        "can_split_traffic": can_split,
        "units": units,
        "client": {
            "endpoint_query": "toolset=context",
            "headers": {},
            "tool_prefix": "mcp__loom__",
        },
        "cutover_listing_sha256": LISTING,
        "per_system_tools": PER_SYSTEM,
        "b_tools": b_tools,
        "b_offered": b_tools,
        "b_tools_sha256": sha("b tools"),
        "corpus_namespace": "bench-read-surface",
        "a5": {
            "tool_search": {
                "main_tools": ["tickets_search"],
                "deferred": ["wiki_search", "metrics_query"],
            },
            "instruction": {"sha256": sha("call independent tools in parallel"), "chars": 34},
            "reduce": {"tool_type": "code_execution_20260101"},
        },
        "arm_system_sha256": {arm: sha(f"system: {arm}") for arm in ("a0", "a5", "b")},
    }


def plan(cohorts: dict[str, dict[str, Any]], arms: Sequence[str]) -> dict[str, Any]:
    return {
        "bench": "read_surface",
        "model": "model-a",
        "system_prompt_sha256": sha("system"),
        "arms": list(arms),
        "arm_tags": {},
        "trials": TRIALS,
        "hold_out_share": 0.2,
        "gate": {"margin_pp": 7.0, "judge_j": 0.9, "repeats": TRIALS, "time_sd_log_ratio": 0.1},
        "judge": {"harness": "longmemeval", "model": "judge-model"},
        "cohorts": cohorts,
    }


def components_section(
    questions: int,
    *,
    spend_share: float | None,
    traffic_share: float,
    tokens: float = 7000.0,
    calls: float = 3.0,
    answer_ms: float = 6500.0,
    integrations: dict[str, dict[str, list[int]]] | None = None,
    live_query_turns: int | None = None,
    dependent_chain_turns: int | None = None,
) -> dict[str, Any]:
    """One cohort of components.json, in the shape `bench/trace_decompose.py` writes:
    the per-question means the report reads, the window, the shares and the lists."""
    split = {"definitions": 900 * calls, "history": tokens * 0.3, "output": tokens * 0.05}
    split["tool_results"] = tokens * 0.25
    split["system"] = tokens - sum(split.values())
    means = {c: round(split.get(c, 0.0), 2) for c in COMPONENTS}
    tool_calls = calls + 1
    return {
        "questions": questions,
        "calls": round(calls * questions),
        "turns": round(calls * questions),
        "tool_calls": round(tool_calls * questions),
        "per_question": {
            key: {"total": round(mean * questions), "mean": mean}
            for key, mean in (("calls", calls), ("turns", calls), ("tool_calls", tool_calls))
        },
        "components": {
            c: {"tokens": round(means[c] * questions), "mean": means[c], "label": "exact"}
            for c in COMPONENTS
        },
        "time": {"wall_ms": {"total": round(answer_ms * questions), "mean": answer_ms}},
        "first_evidence": {"found": questions, "ms": {"mean": round(answer_ms * 0.4, 1)}},
        "window_start": WINDOW[0],
        "window_end": WINDOW[1],
        "spend_share": spend_share,
        "traffic_share": traffic_share,
        "shares": {
            **{c: round(means[c] / tokens, 4) for c in COMPONENTS},
            "tool_time": 0.3,
            "index_tool_time": 0.25,
        },
        "models": [["model-a", WINDOW[0], WINDOW[1]]],
        "prompt_versions": [["prompt-1", WINDOW[0], WINDOW[1]]],
        "live_query_turns": live_query_turns,
        "dependent_chain_turns": dependent_chain_turns,
        "integrations": integrations,
        "tool_calls_by_class": {
            "loom_read": round(questions * 2.5),
            "loom_write": 0,
            "consumer_read": round(questions * 0.2),
            "consumer_write": round(questions * 0.1),
            "other": round(questions * 0.2),
        },
        "tokens_basis": "measured",
    }


def held_back_units(
    cohort: str, n: int, *, seed: int, cost: float = 0.8, time: float = 0.8
) -> list[QuestionRecord]:
    """`n` conversations per arm of a held-back window, as `bench/trace_decompose.py`
    writes questions.jsonl for a cohort file that gives each arm its own cohort: A0's
    cost and time within 20% of their mean, and B's conversation i at `cost` and `time`
    times A0's conversation i."""
    rng = random.Random(seed)
    a0 = [
        (round(0.05 * (1 + rng.uniform(-0.2, 0.2)), 6), round(9000 * (1 + rng.uniform(-0.2, 0.2))))
        for _ in range(n)
    ]
    return [
        question(f"{cohort}-a0", f"a0-{i:03d}", usd, wall) for i, (usd, wall) in enumerate(a0)
    ] + [
        question(f"{cohort}-b", f"b-{i:03d}", round(usd * cost, 6), round(wall * time))
        for i, (usd, wall) in enumerate(a0)
    ]


def question(cohort: str, name: str, cost: float | None, wall_ms: int) -> QuestionRecord:
    return QuestionRecord(
        question=name,
        cohort=cohort,
        trace_ids=(sha(name)[:32],),
        calls=3,
        turns=3,
        batches=2,
        tool_calls=4,
        tokens={c: 0 for c in COMPONENTS} | {"unsplit_input": 7000, "output": 400},
        labels=dict.fromkeys(COMPONENTS, "exact"),
        cost_usd={c: 0.0 for c in COMPONENTS} | {"unsplit_input": cost},
        wall_ms=wall_ms,
        model_ms=wall_ms // 3,
        critical_tool_ms=wall_ms // 4,
        serial_tool_ms=wall_ms // 4,
        gap_ms=wall_ms - wall_ms // 3 - wall_ms // 4,
        overlap_ms=0,
        index_tool_ms=wall_ms // 5,
        first_evidence="found",
        first_evidence_ms=wall_ms // 3,
        tokens_to_first_evidence=3000,
        failed_statements=0,
        failed_by_class={},
        reissued_changed_shape=0,
        reissued_same_shape=0,
        live_query_turns=None,
        dependent_chain_turns=None,
        tools={},
    )


# ---------------------------------------------------------------- worlds


def world() -> World:
    """Three cohorts after a cutover. cohort-a is guarded, main and splits its traffic:
    30 questions with an A/A arm, two B questions broken (so the run-health rule withholds
    both answer-quality gates and the cost verdict reads its first sentence), a held-back
    window of 30 conversations per arm, and two ablation arms, one whose proof failed and
    one whose guard refused too many questions. cohort-b is guarded and main with 6
    units, reported and not gated; cohort-c is an answer app outside the main cohorts."""
    cohort_a = rows("cohort-a", {**SHAPES, "aa": B}, 30, seed=1, broken=(4, 17))
    aa = [r for r in cohort_a if r.arm == "aa" and r.case_id in {f"a-{i:03d}" for i in range(4)}]
    run_rows = (
        [r for r in cohort_a if r.arm != "aa"]
        + rows("cohort-b", SHAPES, 6, seed=2)
        + rows("cohort-c", {"a0": A0, "b": B}, 6, seed=3)
    )
    failure = "b_snippet-a-000-0/call-1: the lever was on in a forwarded call"
    proofs = proofs_of(run_rows + aa) + [
        proof("cohort-a", "b_snippet", (), proved=False, trials=90, failures=(failure,)),
        proof("cohort-a", "b_fanout", (), trials=90, guard_refused_share=0.06),
    ]
    integrations = {"integration-a": {"2026-03-02": [1, 40, 0], "2026-03-09": [0, 38, 2]}}
    return World(
        step={"name": "cutover-week-2", "kind": "after_cutover", "started_at": STEP_AT},
        plan=plan(
            {
                "cohort-a": cohort_plan(30, can_split=True),
                "cohort-b": cohort_plan(6),
                "cohort-c": cohort_plan(6, guarded=False),
            },
            ("a0", "a5", "b", "aa", "b_snippet", "b_fanout"),
        ),
        rows=run_rows,
        aa_rows=aa,
        proofs=proofs,
        calibration={
            "judge_model": "judge-model",
            "tpr": 0.95,
            "fpr": 0.05,
            "n_pos": 200,
            "n_neg": 200,
        },
        ledger=[
            LedgerRow(
                ts="2026-03-18T10:00:00.000Z",
                request_id="req-1",
                prompt_id="b-a-000-0",
                tool_call_id="call-1",
                operation="memory.search",
                namespace="bench-read-surface",
                success=True,
                error_code="",
                upstream_cost_usd=0.0004,
                args={"query": "open incidents"},
            )
        ],
        components={
            "version": 1,
            "cohorts": {
                "cohort-a": components_section(
                    120,
                    spend_share=0.7,
                    traffic_share=0.6667,
                    integrations=integrations,
                    live_query_turns=240,
                    dependent_chain_turns=30,
                ),
                "cohort-b": components_section(
                    40, spend_share=0.2, traffic_share=0.2222, tokens=6500.0, integrations={}
                ),
                "cohort-c": components_section(
                    20, spend_share=0.1, traffic_share=0.1111, tokens=5000.0, calls=2.0
                ),
            },
        },
        held_back={"cohort-a": {"arms": {"a0": "cohort-a-a0", "b": "cohort-a-b"}}},
        questions=held_back_units("cohort-a", 30, seed=5),
        baseline={
            "step": {"name": "baseline", "kind": "baseline", "started_at": "2026-02-20T00:00:00Z"},
            "cohorts": [
                {
                    "cohort": "cohort-a",
                    "decomposition": {
                        "basis": "measured",
                        "per_question": {
                            "tokens": 12000.0,
                            "definitions": 3000.0,
                            "calls": 5.0,
                            "turns": 5.0,
                            "tool_calls": 6.0,
                            "first_evidence_ms": 3600.0,
                            "answer_ms": 9000.0,
                        },
                    },
                }
            ],
        },
        exceptions=[],
        cutovers=[{"cohort": "cohort-a", "at": "2026-03-09T00:00:00Z"}],
        worker_cost={
            "usd": 1.2,
            "questions": 1200,
            "window_start": WINDOW[0],
            "window_end": WINDOW[1],
            "basis": "measured",
        },
        live_legs={
            "window_start": WINDOW[0],
            "window_end": WINDOW[1],
            "legs": {"ran:ok": 170, "ran:error": 10, "skipped:identity": 10, "skipped:budget": 10},
        },
        stale_hits={"window_start": WINDOW[0], "window_end": WINDOW[1], "sampled": 60, "stale": 3},
        replay_classes={
            "semantic": {"n": 320, "delta_pp": 4.5, "lb_pp": 3.2, "ub_pp": 5.8},
            "identifier": {"n": 310, "delta_pp": -0.5, "lb_pp": -2.0, "ub_pp": 1.0},
        },
        rollup={
            "rows": [
                {"turn": "t-1", "response_tokens": 900, "first_evidence_ms": 1500},
                {"turn": "t-2", "response_tokens": 1100, "first_evidence_ms": 1700},
            ]
        },
    )


@dataclasses.dataclass(frozen=True)
class Cohort:
    """A cohort `replay_world` builds: `n` questions in each arm of `shapes`."""

    name: str
    n: int
    shapes: Mapping[str, ArmShape] = dataclasses.field(default_factory=lambda: SHAPES)
    broken: tuple[int, ...] = ()
    wrong: tuple[int, ...] = ()
    guarded: bool = True
    can_split: bool = False


def replay_world(*cohorts: Cohort, kind: str = "replay") -> World:
    """The fixture's deployment records around a run of `cohorts` alone: equal spend
    shares (so every cohort is main), every arm proved, no A/A arm and no held-back
    window."""
    w = world()
    run_rows = [
        r
        for seed, c in enumerate(cohorts, 11)
        for r in rows(c.name, c.shapes, c.n, seed=seed, broken=c.broken, wrong=c.wrong)
    ]
    share = round(1 / len(cohorts), 4)
    arms = sorted({arm for c in cohorts for arm in c.shapes})
    return dataclasses.replace(
        w,
        step={**w.step, "kind": kind},
        plan=plan(
            {c.name: cohort_plan(c.n, guarded=c.guarded, can_split=c.can_split) for c in cohorts},
            arms,
        ),
        rows=run_rows,
        aa_rows=[],
        proofs=proofs_of(run_rows),
        components={
            "version": 1,
            "cohorts": {
                c.name: components_section(4 * c.n, spend_share=share, traffic_share=share)
                for c in cohorts
            },
        },
        held_back={},
        questions=[],
        cutovers=[],
    )


# ---------------------------------------------------------------- writing


def write(w: World, root: Path) -> Path:
    """The world's files under `root` and the manifest that pins them; returns the
    manifest's path."""
    run = root / "run"
    run.mkdir(parents=True, exist_ok=True)
    _json(run / RUN_FILES["plan"], w.plan)
    write_jsonl(run / RUN_FILES["rows"], w.rows)
    write_jsonl(run / RUN_FILES["aa_rows"], w.aa_rows)
    write_proofs(run / RUN_FILES["proofs"], w.proofs)
    write_jsonl(run / RUN_FILES["ledger"], w.ledger)
    names = ["plan", "rows", "aa_rows", "proofs", "ledger"]
    if w.calibration is not None:
        _json(run / RUN_FILES["calibration"], w.calibration)
        names.append("calibration")
    manifest: dict[str, Any] = {
        "step": w.step,
        "components": _pinned(root, "components.json", w.components),
        "run": {
            "folder": "run",
            "sha256": {RUN_FILES[k]: digest(run / RUN_FILES[k]) for k in sorted(names)},
        },
    }
    for key, relative, value in (
        ("baseline_report", "baseline/report.json", w.baseline),
        ("replay_classes", "replay_classes.json", w.replay_classes),
        ("rollup", "rollup.json", w.rollup),
    ):
        if value is not None:
            manifest[key] = _pinned(root, relative, value)
    if w.held_back:
        held = root / "held_back" / "questions.jsonl"
        held.parent.mkdir(parents=True, exist_ok=True)
        write_jsonl(held, w.questions)
        ref = {"path": "held_back/questions.jsonl", "sha256": digest(held)}
        manifest["held_back"] = {
            cohort: entry if "cannot_split" in entry else {"questions": ref, **entry}
            for cohort, entry in w.held_back.items()
        }
    for key in ("exceptions", "cutovers"):
        if getattr(w, key):
            manifest[key] = getattr(w, key)
    for key in ("worker_cost", "live_legs", "stale_hits"):
        if getattr(w, key) is not None:
            manifest[key] = getattr(w, key)
    path = root / "manifest.json"
    _json(path, manifest)
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pinned(root: Path, relative: str, value: Any) -> dict[str, str]:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    _json(path, value)
    return {"path": relative, "sha256": digest(path)}


def _json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    write(world(), Path(sys.argv[1]))
