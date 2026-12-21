"""The read-surface run folder: one record shape per file, written by the run and read by
the reports and proofs computed from a finished run.

`bench/read_surface.py run` writes the files `RUN_FILES` names; a report regenerates
from them alone. The measured-goal report (`bench/goal_report.py`) reads them through a
manifest (`load_manifest`) that names each record file by its path and sha256, beside the
trace decomposition (`load_components`) and the held-back window. Every loader raises
ValueError naming the file, the line and the key it could not read, so nothing computes
from a half-read record. Timestamps are ISO-8601 UTC with `Z`. The module does no I/O
beyond the files it is given.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import types
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, Literal, Union, cast, get_args, get_origin, get_type_hints

from bench._gate import JudgeCalibration, parse_calibration
from bench.agent_arms import canonical_json
from bench.agent_loop import RequestHead, RequestUsage
from bench.raw_sessions import plan_sha256
from bench.trace_decompose import COMPONENTS, QuestionRecord

RUN_FILES: Final = {
    "plan": "plan.json",  # the run's plan, copied into the folder
    "trials": "trials.jsonl",  # one TrialRecord per trial that ran
    "transcripts": "transcripts",  # <prompt_id>.json per trial: the system and messages sent
    "ledger": "ledger.jsonl",  # one LedgerRow per ledger row the run's prompt ids hold
    "proofs": "proofs.json",  # one Proof per (cohort, arm)
    "rows": "rows.jsonl",  # one Row per trial of every arm but aa
    "aa_rows": "aa_rows.jsonl",  # the A/A arm's Rows: the noise band
    "calibration": "calibration.json",  # the label judge's TPR and FPR on known answers
    "spend": "spend.jsonl",  # the spend ledger's journal
}
Basis = Literal["measured", "estimated", "modelled"]
BASES: Final = frozenset(get_args(Basis))
ReportKind = Literal["baseline", "replay", "after_cutover"]
REPORT_KINDS: Final = get_args(ReportKind)
# The broken reason of a trial the label judge could not grade: its question has gold.
JUDGE_FAILURE: Final = "judge_failure"
# The per-question figures the report reads from a decomposition cohort: tokens, tool
# definition tokens per model call, model calls, turns, tool calls, and the mean time to
# first evidence (None when no question found any) and to the answer, in ms.
PER_QUESTION: Final = (
    "tokens",
    "definitions",
    "calls",
    "turns",
    "tool_calls",
    "first_evidence_ms",
    "answer_ms",
)


@dataclasses.dataclass(frozen=True, slots=True)
class A5Record:
    """A cohort's client techniques as the plan records them; None is a technique the
    cohort's client cannot run, with its reason in `omitted`."""

    main_tools: tuple[str, ...] | None  # the tools offered before a tool search
    deferred: tuple[str, ...]  # the per-system tools a tool search loads
    instruction_sha256: str | None  # the parallel-call instruction
    reduce_tool_type: str | None  # the code-execution tool type of the reduce path
    omitted: Mapping[str, str]  # technique -> the reason it is omitted


@dataclasses.dataclass(frozen=True, slots=True)
class CohortPlan:
    cohort: str
    unit: str
    guarded: bool
    can_split_traffic: bool
    units: int  # the plan's items of the cohort
    listing: str
    listing_sha256: str  # the listing the cohort mounts at cutover
    a5: A5Record
    corpus_namespace: str  # where arm B's Loom calls read, and its ledger rows land
    tool_prefix: str  # how the cohort's client names Loom's tools to the model
    per_system: Mapping[str, Mapping[str, str]]  # tool name -> {system, kind}
    b_tools: tuple[str, ...]  # arm B's tools: the listing (prefixed), then the residual tools
    b_offered: tuple[str, ...]  # those offered before a tool search
    b_tools_sha256: str
    systems: Mapping[str, str]  # arm -> sha256 of its system prompt (aa sends b's)


@dataclasses.dataclass(frozen=True, slots=True)
class Plan:
    plan_sha256: str
    model: str
    prompt_sha256: str
    margin_pp: float
    trials: int
    hold_out: float
    arms: tuple[str, ...]
    arm_tags: Mapping[str, tuple[str, ...]]
    cohorts: tuple[CohortPlan, ...]
    judge_model: str
    judge_fingerprint: str  # "" until the plan records one
    judge_youden_j: float | None
    time_sd_log_ratio: float | None

    def cohort(self, name: str) -> CohortPlan:
        return next(c for c in self.cohorts if c.cohort == name)


@dataclasses.dataclass(frozen=True, slots=True)
class CallTrace:
    """One call of a trial as the runner saw it, without its result text."""

    prompt_id: str
    tool_call_id: str  # the tool_use id, suffixed for a call the runner made for it
    tool: str
    op: str  # "" for a per-system or tool-search call
    caller: str  # the tool_use's caller (direct, or a code-execution type), or "runner"
    turn: int
    ended_ms: int
    latency_ms: int
    is_error: bool
    forwarded: bool  # reached the bench server
    system: str = ""  # a per-system call's system and kind
    kind: str = ""
    recording_miss: bool = False
    ignored_args: tuple[str, ...] = ()  # the reply's ignored_args
    loaded: tuple[str, ...] = ()  # a tool search's: the tool names it loaded
    guard_refused: bool = False
    switch_overrode: tuple[str, ...] = ()
    expanded: tuple[Mapping[str, Any], ...] = ()


@dataclasses.dataclass(frozen=True, slots=True)
class TrialRecord:
    case_id: str
    cohort: str
    arm: str
    trial: int
    prompt_id: str
    answer_sha256: str  # the answer text stays in the transcript
    error: str
    broken: str  # "", "recording_miss: <tool>", "loom_unreachable", "judge_failure", or error
    heads: tuple[RequestHead, ...]
    calls: tuple[CallTrace, ...]
    tool_search_calls: int
    requests: tuple[RequestUsage, ...]
    model_cost_usd: float
    answer_ms: int  # the loop's wall time on the runner's monotonic clock
    listing_sha256: str  # definition_sha256 of the Loom listing offered; "" for a0 and a5
    tools_sha256: str  # definition_sha256 of the tools the runner built for the arm, unprefixed


@dataclasses.dataclass(frozen=True, slots=True)
class LedgerRow:
    ts: str
    request_id: str
    prompt_id: str
    tool_call_id: str
    operation: str
    namespace: str
    success: bool
    error_code: str
    upstream_cost_usd: float
    args: Mapping[str, str]  # the row's args map


@dataclasses.dataclass(frozen=True, slots=True)
class Proof:
    """Whether one (cohort, arm) ran with its planned treatment, from its transcripts and
    its ledger rows; no number of an arm whose proof failed is printed."""

    cohort: str
    arm: str
    proved: bool
    trials: int
    calls: int  # Loom calls checked against the ledger (0 for a0 and a5)
    failures: tuple[str, ...]  # the first 20: "<prompt_id>[/<tool_call_id>]: <reason>"
    failures_total: int
    counted_apart: Mapping[str, int]  # residual_write, residual_lookup, writes_refused, ...
    broken: Mapping[str, str]  # case_id -> reason: the gate's broken runs
    programmatic_trials: int  # trials in which code called a tool
    interpretable: bool = True
    guard_refused_share: float | None = None
    notes: tuple[str, ...] = ()
    listing_sha256: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class Row:
    """One trial's figures; rows.jsonl and aa_rows.jsonl hold one per trial that ran."""

    arm: str
    cohort: str
    case_id: str
    cluster: str
    trial: int
    status: Literal["ok", "broken"]
    broken_reason: str
    stratum: str
    hop: Literal["single", "multi", "linked_multi"]
    tokens_uncached: int
    tokens_cache_write: int
    tokens_cache_read: int
    tokens_output: int
    tokens_basis: Basis
    tokens_by_part: Mapping[str, int]  # the decomposition's components, over the requests
    definitions_count: int  # tools offered per model request, the mean rounded
    definitions_basis: Literal["exact", "estimated"]
    model_calls: int
    tool_calls: int
    tool_turns: int
    first_evidence_ms: int | None
    first_evidence_basis: Literal["citation_map", "gold", "proxy"]
    answer_ms: int
    tool_time_critical_ms: int
    upstream_calls: int
    model_cost_usd: float
    model_cost_basis: Basis
    loom_cost_usd: float  # the trial's ledger rows' upstream cost
    label: str  # CORRECT | WRONG | "" (not judged)
    gold_in_reach: bool | None
    selection_error: bool | None
    guard_refused: bool
    listing_sha256: str


# ---------------------------------------------------------------- report inputs


@dataclasses.dataclass(frozen=True, slots=True)
class Step:
    name: str
    kind: ReportKind
    started_at: datetime  # the report's date: it prints no wall clock


@dataclasses.dataclass(frozen=True, slots=True)
class CohortComponents:
    """One cohort section of `bench/trace_decompose.py`'s components.json."""

    cohort: str
    window_start: datetime
    window_end: datetime
    units: int  # questions
    spend_share: float | None  # None when a cohort's cost is unknown
    traffic_share: float
    shares: Mapping[str, float]  # each component's token share, tool_time, index_tool_time
    per_question: Mapping[str, float | None]  # PER_QUESTION keys
    models: tuple[tuple[str, datetime, datetime], ...]  # (model, first, last) in the window
    prompt_versions: tuple[tuple[str, datetime, datetime], ...]
    live_query_turns: int | None
    dependent_chain_turns: int | None
    # integration -> week (its Monday, UTC) -> (fallback questions, questions in scope,
    # read-before-write lookups counted apart); None without an integration map
    integrations: Mapping[str, Mapping[date, tuple[int, int, int]]] | None
    tool_calls_by_class: Mapping[str, int]
    tokens_basis: str


HeldBackArm = Literal["a0", "b"]
HELD_BACK_ARMS: Final = get_args(HeldBackArm)


@dataclasses.dataclass(frozen=True, slots=True)
class HeldBackUnit:
    """One conversation or run of the held-back window: one decomposition question, so a
    unit's turns are never resampled apart."""

    unit: str
    arm: HeldBackArm
    token_cost_usd: float | None  # the unit's tokens at the decomposition's prices; None unpriced
    answer_ms: int


@dataclasses.dataclass(frozen=True, slots=True)
class HeldBack:
    units: tuple[HeldBackUnit, ...]  # both arms; () with cannot_split
    cannot_split: str = ""  # why the cohort's traffic cannot be split


@dataclasses.dataclass(frozen=True, slots=True)
class OwnerException:
    cohort: str
    owner: str
    reason: str
    figures: Mapping[str, float]


@dataclasses.dataclass(frozen=True, slots=True)
class WorkerCost:
    """Loom's background work over a window, amortised over its questions."""

    usd: float
    questions: int
    window_start: datetime
    window_end: datetime
    basis: str


@dataclasses.dataclass(frozen=True, slots=True)
class LiveLegs:
    """A saved count of live legs over a window by "<state>:<reason>", never a live query."""

    window_start: datetime
    window_end: datetime
    legs: Mapping[str, int]


@dataclasses.dataclass(frozen=True, slots=True)
class StaleHits:
    """A sample of cited hits re-read fresh, and how many had changed."""

    window_start: datetime
    window_end: datetime
    sampled: int
    stale: int


@dataclasses.dataclass(frozen=True, slots=True)
class ClassRecall:
    """One query class's recall@10 in a replay: B against the baseline, in points."""

    n: int  # queries
    delta_pp: float
    lb_pp: float


@dataclasses.dataclass(frozen=True, slots=True)
class Manifest:
    """Every stored record one measured-goal report reads, each file checked against the
    sha256 the manifest names."""

    root: Path
    step: Step
    decomposition: tuple[CohortComponents, ...]
    plan: Plan | None  # None for a baseline without a replay
    rows: tuple[Row, ...]
    aa_rows: tuple[Row, ...]
    proofs: Mapping[tuple[str, str], Proof]
    calibration: JudgeCalibration | None
    baseline_report: Mapping[str, Any] | None  # a stored report.json
    held_back: Mapping[str, HeldBack]
    exceptions: tuple[OwnerException, ...]
    cutovers: tuple[tuple[str, datetime], ...]
    worker_cost: WorkerCost | None
    replay_classes: Mapping[str, ClassRecall] | None  # by query class
    rollup: Mapping[str, Any] | None  # a saved cost.summary answer by turn
    live_legs: LiveLegs | None
    stale_hits: StaleHits | None


# ---------------------------------------------------------------- readers and writers


def load_plan(path: Path) -> Plan:
    """The run's plan (`bench/read_surface.py plan`'s JSON) as the proofs and reports
    read it."""
    raw = _read_json(path)
    at = _Keys(path.name)
    gate, judge = at.obj(raw, "gate"), at.obj(raw, "judge")
    return Plan(
        plan_sha256=plan_sha256(raw),
        model=at.get(raw, "model"),
        prompt_sha256=at.get(raw, "system_prompt_sha256"),
        margin_pp=at.get(gate, "margin_pp", "gate"),
        trials=at.get(raw, "trials"),
        hold_out=at.get(raw, "hold_out_share"),
        arms=tuple(at.get(raw, "arms")),
        arm_tags={k: tuple(v) for k, v in at.get(raw, "arm_tags").items()},
        cohorts=tuple(
            _cohort_plan(name, entry, at) for name, entry in at.obj(raw, "cohorts").items()
        ),
        judge_model=at.get(judge, "model", "judge"),
        judge_fingerprint=str(judge.get("fingerprint") or ""),
        judge_youden_j=gate.get("judge_j"),
        time_sd_log_ratio=gate.get("time_sd_log_ratio"),
    )


def _cohort_plan(name: str, entry: Mapping[str, Any], at: _Keys) -> CohortPlan:
    where = f"cohorts.{name}"
    a5 = at.obj(entry, "a5", where)
    techniques = {key: a5.get(key) or {} for key in ("tool_search", "instruction", "reduce")}
    search = techniques["tool_search"]
    return CohortPlan(
        cohort=name,
        unit=at.get(entry, "unit", where),
        guarded=at.get(entry, "guarded", where),
        can_split_traffic=at.get(entry, "can_split_traffic", where),
        units=at.get(entry, "units", where),
        listing=at.get(entry, "listing", where),
        listing_sha256=at.get(entry, "cutover_listing_sha256", where),
        a5=A5Record(
            main_tools=tuple(search["main_tools"]) if "main_tools" in search else None,
            deferred=tuple(search.get("deferred") or ()),
            instruction_sha256=techniques["instruction"].get("sha256"),
            reduce_tool_type=techniques["reduce"].get("tool_type"),
            omitted={k: str(t["omitted"]) for k, t in techniques.items() if "omitted" in t},
        ),
        corpus_namespace=at.get(entry, "corpus_namespace", where),
        tool_prefix=at.get(at.obj(entry, "client", where), "tool_prefix", f"{where}.client"),
        per_system=at.get(entry, "per_system_tools", where),
        b_tools=tuple(at.get(entry, "b_tools", where)),
        b_offered=tuple(at.get(entry, "b_offered", where)),
        b_tools_sha256=at.get(entry, "b_tools_sha256", where),
        systems=at.get(entry, "arm_system_sha256", where),
    )


def read_jsonl[T](path: Path, cls: type[T]) -> list[T]:
    """One `cls` per non-empty line."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise ValueError(f"{path.name}: {e.strerror or e}") from e
    records = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        where = f"{path.name}: line {n}"
        try:
            value = json.loads(line)
        except ValueError as e:
            raise ValueError(f"{where}: not JSON") from e
        records.append(_decode(cls, value, where))
    return records


def write_jsonl(path: Path, records: Iterable[Any]) -> None:
    """Dataclasses as sorted-key JSON, one a line."""
    path.write_text(
        "".join(canonical_json(dataclasses.asdict(r)) + "\n" for r in records), encoding="utf-8"
    )


def load_proofs(path: Path) -> dict[tuple[str, str], Proof]:
    """(cohort, arm) -> Proof."""
    raw = _read_json(path)
    if not isinstance(raw, list):
        raise ValueError(f"{path.name}: not a list of proofs")
    proofs = [_decode(Proof, value, f"{path.name}: proof {i}") for i, value in enumerate(raw)]
    return {(p.cohort, p.arm): p for p in proofs}


def write_proofs(path: Path, proofs: Iterable[Proof]) -> None:
    path.write_text(
        json.dumps([dataclasses.asdict(p) for p in proofs], sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def load_components(path: Path) -> tuple[CohortComponents, ...]:
    """The cohorts of a components.json, as `bench/trace_decompose.py` writes it."""
    at = _Keys(path.name)
    cohorts = at.obj(_read_json(path), "cohorts")
    return tuple(_cohort_components(name, at.obj(cohorts, name), at) for name in cohorts)


def _cohort_components(name: str, section: Mapping[str, Any], at: _Keys) -> CohortComponents:
    where = f"cohorts.{name}"

    def mean(*keys: str) -> float | None:
        value: Any = section
        for i, key in enumerate(keys):
            value = at.get(value, key, ".".join((where, *keys[:i])))
            if value is None:
                return None
        return float(value)

    calls = at.get(section, "calls", where)
    definitions = mean("components", "definitions", "tokens") or 0.0
    return CohortComponents(
        cohort=name,
        window_start=at.utc(section, "window_start", where),
        window_end=at.utc(section, "window_end", where),
        units=at.get(section, "questions", where),
        spend_share=at.get(section, "spend_share", where),
        traffic_share=at.get(section, "traffic_share", where),
        shares=at.obj(section, "shares", where),
        per_question={
            "tokens": sum(mean("components", c, "mean") or 0.0 for c in COMPONENTS),
            "definitions": definitions / calls if calls else None,
            "calls": mean("per_question", "calls", "mean"),
            "turns": mean("per_question", "turns", "mean"),
            "tool_calls": mean("per_question", "tool_calls", "mean"),
            "first_evidence_ms": mean("first_evidence", "ms", "mean"),
            "answer_ms": mean("time", "wall_ms", "mean"),
        },
        models=at.spans(section, "models", where),
        prompt_versions=at.spans(section, "prompt_versions", where),
        live_query_turns=at.get(section, "live_query_turns", where),
        dependent_chain_turns=at.get(section, "dependent_chain_turns", where),
        integrations=_integrations(section, where, at),
        tool_calls_by_class=at.obj(section, "tool_calls_by_class", where),
        tokens_basis=at.get(section, "tokens_basis", where),
    )


def _integrations(
    section: Mapping[str, Any], where: str, at: _Keys
) -> dict[str, dict[date, tuple[int, int, int]]] | None:
    """integration -> week (its Monday) -> (fallback questions, questions in scope,
    read-before-write lookups); None when the decomposition ran without a map."""
    if at.get(section, "integrations", where) is None:
        return None
    integrations = at.obj(section, "integrations", where)
    where = f"{where}.integrations"
    out: dict[str, dict[date, tuple[int, int, int]]] = {}
    for integration in integrations:
        weeks: dict[date, tuple[int, int, int]] = {}
        for week, cell in at.obj(integrations, integration, where).items():
            key = f"{where}.{integration}.{week}"
            fallback, in_scope, lookups = at.fixed_counts(cell, 3, key)
            weeks[at.day(week, key)] = (fallback, in_scope, lookups)
        out[integration] = weeks
    return out


def load_manifest(path: Path) -> Manifest:
    """The records one report reads. The manifest names each file by a path relative to
    it and its sha256, and the run folder's files by their `RUN_FILES` names; a file that
    is missing or whose digest differs is refused, so a report regenerates only from the
    records it names."""
    raw = _read_json(path)
    at = _Keys(path.name)
    if not isinstance(raw, dict):
        raise ValueError(f"{path.name}: not a JSON object")
    root = path.parent
    questions: dict[Path, list[QuestionRecord]] = {}  # a file two cohorts' entries share

    def named(ref: Any, where: str) -> Path:
        if not isinstance(ref, dict):
            raise ValueError(f"{path.name}: {where} is not a {{path, sha256}} object")
        return _verified(root, at.get(ref, "path", where), at.get(ref, "sha256", where))

    def optional(key: str) -> Path | None:
        return None if raw.get(key) is None else named(raw[key], key)

    step_raw = at.obj(raw, "step")
    kind = at.get(step_raw, "kind", "step")
    if kind not in REPORT_KINDS:
        raise ValueError(f"{path.name}: step.kind {kind!r} is not one of {', '.join(REPORT_KINDS)}")
    step = Step(at.get(step_raw, "name", "step"), kind, at.utc(step_raw, "started_at", "step"))
    run = _run_files(at.maybe(raw, "run"), root, at)
    if kind != "baseline" and not {"plan", "rows", "proofs"} <= run.keys():
        raise ValueError(f"{path.name}: a {kind} report needs the run's plan, rows and proofs")
    calibration = None
    if "calibration" in run:
        try:
            calibration = parse_calibration(str(run["calibration"]))
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"{RUN_FILES['calibration']}: not a calibration: {e}") from e
    baseline, rollup = (
        None if (p := optional(key)) is None else _read_json(p)
        for key in ("baseline_report", "rollup")
    )
    classes = optional("replay_classes")
    held_back = at.maybe(raw, "held_back") or {}
    return Manifest(
        root=root,
        step=step,
        decomposition=load_components(named(at.get(raw, "components"), "components")),
        plan=load_plan(run["plan"]) if "plan" in run else None,
        rows=tuple(read_jsonl(run["rows"], Row)) if "rows" in run else (),
        aa_rows=tuple(read_jsonl(run["aa_rows"], Row)) if "aa_rows" in run else (),
        proofs=load_proofs(run["proofs"]) if "proofs" in run else {},
        calibration=calibration,
        baseline_report=baseline,
        held_back={
            cohort: _held_back(cohort, at.obj(held_back, cohort, "held_back"), named, questions, at)
            for cohort in held_back
        },
        exceptions=tuple(
            OwnerException(
                cohort=at.get(e, "cohort", f"exceptions[{i}]"),
                owner=at.get(e, "owner", f"exceptions[{i}]"),
                reason=at.get(e, "reason", f"exceptions[{i}]"),
                figures=at.obj(e, "figures", f"exceptions[{i}]"),
            )
            for i, e in enumerate(at.objects(raw, "exceptions"))
        ),
        cutovers=tuple(
            (at.get(c, "cohort", f"cutovers[{i}]"), at.utc(c, "at", f"cutovers[{i}]"))
            for i, c in enumerate(at.objects(raw, "cutovers"))
        ),
        worker_cost=None
        if (w := at.maybe(raw, "worker_cost")) is None
        else WorkerCost(
            usd=at.number(w, "usd", "worker_cost"),
            questions=at.count(w, "questions", "worker_cost"),
            window_start=at.utc(w, "window_start", "worker_cost"),
            window_end=at.utc(w, "window_end", "worker_cost"),
            basis=at.get(w, "basis", "worker_cost"),
        ),
        replay_classes=None if classes is None else _class_recall(classes),
        rollup=rollup,
        live_legs=None
        if (legs := at.maybe(raw, "live_legs")) is None
        else LiveLegs(
            window_start=at.utc(legs, "window_start", "live_legs"),
            window_end=at.utc(legs, "window_end", "live_legs"),
            legs=at.counts(legs, "legs", "live_legs"),
        ),
        stale_hits=None
        if (hits := at.maybe(raw, "stale_hits")) is None
        else StaleHits(
            window_start=at.utc(hits, "window_start", "stale_hits"),
            window_end=at.utc(hits, "window_end", "stale_hits"),
            sampled=at.count(hits, "sampled", "stale_hits"),
            stale=at.count(hits, "stale", "stale_hits"),
        ),
    )


def _verified(root: Path, relative: str, sha256: str) -> Path:
    path = root / relative
    try:
        got = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as e:
        raise ValueError(f"{relative}: the manifest names it, but it cannot be read: {e}") from e
    if got != sha256:
        raise ValueError(
            f"{relative}: sha256 {got} differs from the manifest's {sha256}: the records "
            "changed after the report was planned"
        )
    return path


def _run_files(run: Mapping[str, Any] | None, root: Path, at: _Keys) -> dict[str, Path]:
    """The run folder's files the manifest pins, by `RUN_FILES` key: `run` is {"folder",
    "sha256": {file name: digest}}."""
    if run is None:
        return {}
    folder = at.get(run, "folder", "run")
    keys = {name: key for key, name in RUN_FILES.items()}
    files = {}
    for name, digest in at.obj(run, "sha256", "run").items():
        if name not in keys:
            raise ValueError(f"{at.file}: run.sha256.{name} is not a run folder file")
        files[keys[name]] = _verified(root, f"{folder}/{name}", digest)
    return files


def _held_back(
    cohort: str,
    entry: Mapping[str, Any],
    named: Callable[[Any, str], Path],
    questions: dict[Path, list[QuestionRecord]],
    at: _Keys,
) -> HeldBack:
    """A cohort's held-back window: each decomposition question of the cohorts the entry
    names for its two arms is one unit; an arm it does not name has none."""
    where = f"held_back.{cohort}"
    if "cannot_split" in entry:
        return HeldBack((), str(entry["cannot_split"]))
    path = named(at.get(entry, "questions", where), f"{where}.questions")
    if path not in questions:
        questions[path] = read_jsonl(path, QuestionRecord)
    records = questions[path]
    units = []
    for arm, name in at.obj(entry, "arms", where).items():
        if arm not in HELD_BACK_ARMS:
            raise ValueError(f"{at.file}: {where}.arms.{arm} is not a0 or b")
        mine = [r for r in records if r.cohort == name]
        if not mine:
            raise ValueError(
                f"{path.name}: no question of cohort {name}, the {arm} arm of {cohort}"
            )
        units += [
            HeldBackUnit(r.question, cast(HeldBackArm, arm), _priced(r.cost_usd), r.wall_ms)
            for r in mine
        ]
    return HeldBack(tuple(units))


def _class_recall(path: Path) -> dict[str, ClassRecall]:
    """The per-class recall file: each query class's queries and its recall@10 change
    with the lower bound, in points."""
    classes, at = _read_json(path), _Keys(path.name)
    if not isinstance(classes, dict):
        raise ValueError(f"{at.file}: not an object of query classes")
    return {
        name: ClassRecall(
            n=int(at.number(at.obj(classes, name), "n", name)),
            delta_pp=at.number(classes[name], "delta_pp", name),
            lb_pp=at.number(classes[name], "lb_pp", name),
        )
        for name in sorted(classes)
    }


def _priced(costs: Mapping[str, float | None]) -> float | None:
    """A question's cost over its components; None when one is unpriced."""
    known = [c for c in costs.values() if c is not None]
    return sum(known) if len(known) == len(costs) else None


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ValueError(f"{path.name}: {e.strerror or e}") from e
    except ValueError as e:
        raise ValueError(f"{path.name}: not JSON") from e


@dataclasses.dataclass(frozen=True)
class _Keys:
    """Reads keys of one JSON document, naming the file and the key path it lacks."""

    file: str

    def get(self, obj: Mapping[str, Any], key: str, where: str = "") -> Any:
        if key not in obj:
            raise ValueError(f"{self.file}: no {_key(where, key)}")
        return obj[key]

    def obj(self, obj: Mapping[str, Any], key: str, where: str = "") -> Mapping[str, Any]:
        value = self.get(obj, key, where)
        if not isinstance(value, dict):
            raise ValueError(f"{self.file}: {_key(where, key)} is not an object")
        return value

    def maybe(self, obj: Mapping[str, Any], key: str, where: str = "") -> Mapping[str, Any] | None:
        """An optional object: None when the key is absent or null."""
        return None if obj.get(key) is None else self.obj(obj, key, where)

    def objects(self, obj: Mapping[str, Any], key: str, where: str = "") -> list[Mapping[str, Any]]:
        """An optional list of objects: [] when the key is absent or null."""
        value = obj.get(key)
        if value is None:
            return []
        if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
            raise ValueError(f"{self.file}: {_key(where, key)} is not a list of objects")
        return value

    def fixed(self, value: Any, size: int, at: str) -> list[Any]:
        """A list of exactly `size` entries, such as a [name, first, last] triple."""
        if not isinstance(value, list) or len(value) != size:
            raise ValueError(f"{self.file}: {at} is not a list of {size} entries")
        return value

    def number(self, obj: Mapping[str, Any], key: str, where: str = "") -> float:
        value = self.get(obj, key, where)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{self.file}: {_key(where, key)} is not a number")
        return value

    def count(self, obj: Mapping[str, Any], key: str, where: str = "") -> int:
        return self._count(self.get(obj, key, where), _key(where, key))

    def counts(self, obj: Mapping[str, Any], key: str, where: str = "") -> dict[str, int]:
        """An object of counts by name, such as live legs by state and reason."""
        value, at = self.obj(obj, key, where), _key(where, key)
        return {name: self._count(n, f"{at}.{name}") for name, n in value.items()}

    def fixed_counts(self, value: Any, size: int, at: str) -> list[int]:
        """A list of exactly `size` counts, such as a fallback cell."""
        return [self._count(n, f"{at}[{i}]") for i, n in enumerate(self.fixed(value, size, at))]

    def utc(self, obj: Mapping[str, Any], key: str, where: str = "") -> datetime:
        """An ISO-8601 timestamp with its zone, in UTC; a naive one is refused."""
        return self._utc(self.get(obj, key, where), _key(where, key))

    def day(self, value: str, at: str) -> date:
        try:
            return date.fromisoformat(value)
        except ValueError as e:
            raise ValueError(f"{self.file}: {at} is not an ISO-8601 date") from e

    def spans(
        self, obj: Mapping[str, Any], key: str, where: str
    ) -> tuple[tuple[str, datetime, datetime], ...]:
        """[name, first, last] triples."""
        at = _key(where, key)
        value = self.get(obj, key, where)
        if not isinstance(value, list):
            raise ValueError(f"{self.file}: {at} is not a list")
        spans = []
        for i, entry in enumerate(value):
            span = f"{at}[{i}]"
            name, first, last = self.fixed(entry, 3, span)
            spans.append((str(name), self._utc(first, span), self._utc(last, span)))
        return tuple(spans)

    def _count(self, value: Any, at: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{self.file}: {at} is not a non-negative integer")
        return value

    def _utc(self, value: Any, at: str) -> datetime:
        try:
            when = datetime.fromisoformat(value)
        except (TypeError, ValueError) as e:
            raise ValueError(f"{self.file}: {at} is not an ISO-8601 timestamp") from e
        if when.tzinfo is None:
            raise ValueError(f"{self.file}: {at} is naive; write it in UTC with Z")
        return when.astimezone(UTC)


def _key(where: str, key: str) -> str:
    """A key's path in its document."""
    return f"{where}.{key}" if where else key


@functools.cache
def _hints(cls: type) -> dict[str, Any]:
    return get_type_hints(cls)


def _decode(tp: Any, value: Any, where: str) -> Any:
    """`value` read as type `tp`: a dataclass from an object, whose every field without a
    default must be present; a tuple from a list; a mapping from an object."""
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        if not isinstance(value, dict):
            raise ValueError(f"{where}: not an object")
        hints = _hints(tp)
        kwargs = {}
        for f in dataclasses.fields(tp):
            if f.name in value:
                kwargs[f.name] = _decode(hints[f.name], value[f.name], f"{where}: {f.name}")
            elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                raise ValueError(f"{where}: no {f.name}")
        return tp(**kwargs)
    origin = get_origin(tp)
    if origin in (Union, types.UnionType):
        if value is None:
            return None
        (inner,) = [a for a in get_args(tp) if a is not type(None)]
        return _decode(inner, value, where)
    if origin is tuple:
        if not isinstance(value, list):
            raise ValueError(f"{where}: not a list")
        return tuple(_decode(get_args(tp)[0], v, where) for v in value)
    if origin is Mapping or origin is dict:
        if not isinstance(value, dict):
            raise ValueError(f"{where}: not an object")
        return {str(k): _decode(get_args(tp)[1], v, where) for k, v in value.items()}
    return value
