"""The corrections study: four arms, eight-task series, one Loom namespace per series.

Each series runs a profile's tasks in base-commit order, and every attempt of a Loom
series reads what the earlier ones left in the series namespace. `one_shot` calls
`prepare`, `qualify`, `run` and, in its `finally`, `preserve`. `plan` and `report` run
from the command line without Harbor, which is imported only where trials run:

    python -m examples.software_factory.harbor.corrections plan --eval flask --repeats 1 \\
        --max-spend-usd 300
    python -m examples.software_factory.harbor.corrections report OUT [OUT ...]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from functools import partial
from pathlib import Path

from examples.software_factory.factory.model import digest

from .arms import SERIES_REPEATS, SERIES_TASKS, STUDY_ARMS, series_id, validate_series_schedule
from .billing import ExtractionRowsMissing, audit_provider_costs, extraction_row, load_ledger
from .cache_start import observed_cache_ttl_s
from .conventions import (
    CORRECTION_HEADER,
    NO_LOOM_QUALIFY_ATTEMPTS,
    ORACLE_QUALIFY_ATTEMPTS,
    ConventionsMissing,
    active,
    added_lines,
    conventions_path,
    exercised,
    leaks,
    qualification_plan,
    replacement_pairs,
    replacement_states,
)
from .conventions import load as load_conventions
from .conventions import qualify as qualify_conventions
from .corrections_report import (
    LOOM_ARMS,
    QUALIFIED,
    SUMMARY,
    Refused,
    earlier_launch,
    failure_counts,
    json_lines,
    observe_attempt,
    qualified_sha256,
    report_text,
    summary_lines,
)
from .runtime import read, write
from .scopes import binding_for, series_subject

SOLVER_MODEL = "claude-sonnet-5-5"
# The planning figure for one attempt: solver $3 plus Loom roles $0.6.
PER_ATTEMPT_HIGH_USD = 3.60
CORRECTIONS_MIN_EFFECT = 0.30
REPEAT_ATTEMPTS = SERIES_TASKS * len(STUDY_ARMS)
AGENT = "examples.software_factory.harbor.series_agent:SeriesClaudeCode"
RECEIPT = "series-agent.json"
FIRST_STREAM = "claude-code.txt"
JOURNAL = "attempts.jsonl"
LEDGER = "ledger.jsonl"
# The launch's conventions file with only the qualified conventions: what the series reads.
QUALIFIED_CONVENTIONS = "qualified.conventions.json"
QUALIFY_ATTEMPTS_PER_TASK = NO_LOOM_QUALIFY_ATTEMPTS + ORACLE_QUALIFY_ATTEMPTS
# The capture barrier: the extraction queue empties within 10 minutes (polled at the
# queue's own interval), a recording arm's turns land within 2 minutes.
QUEUE_TIMEOUT_S = 600
POLL_S = 15
TURNS_TIMEOUT_S = 120
BILL_TIMEOUT_S = 60
BILL_POLL_S = 2
# A Loom read the controller makes is tried this often, with a growing pause, before
# a transient server or transport error ends the launch.
READ_TRIES = 3
READ_BACKOFF_S = 2
READS = frozenset(
    {"memory.extraction_status", "memory.list", "conversation.list", "conversation.search"}
)
# The plugin's hooks need Node 18 or later.
NODE_MAJOR_MIN = 18
REACH_PHRASE_CHARS = 80
STATUS_LIMIT = 500
# How a failed agent run ended, by the last step `series-agent.json` recorded.
STEP_FAILURES = {
    "task": "environment",
    "round-1": "resume",
    "round-2": "resume",
    "drain": "drain_timeout",
}
ATTEMPT_ENDS = ("completed", "infra_failed", "capture_missing", "gateway_blocked")
PROBE_MESSAGES = [
    {"role": "user", "content": "In this project the deploy script lives in tools/release.sh."},
    {"role": "assistant", "content": "Noted: tools/release.sh deploys."},
]


class CorrectionsStopped(RuntimeError):
    """The launch ends here; `preserve` keeps its finished repeats."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# Planning (no Harbor, no network)


def profile_tasks(root: Path, evaluation: str) -> list[dict]:
    """The profile's tasks in its suite lock's order, which is base-commit order."""
    lock = read(Path(root) / "examples/software_factory/evals" / evaluation / "suite.lock.json")
    return [{"task_id": t["task_id"], "base_commit": t["base_commit"]} for t in lock["tasks"]]


def plan_series(
    tasks_in_base_order, repository: str, repeats: int, *, repeats_from=0
) -> list[dict]:
    """The frozen schedule: repeat, then task in base-commit order, then arm."""
    rows = []
    for repeat in range(repeats_from, repeats):
        for index, task_id in enumerate(tasks_in_base_order, start=1):
            for arm, spec in STUDY_ARMS.items():
                rows.append(
                    {
                        "order": len(rows),
                        "repository": repository,
                        "repeat": repeat,
                        "task_id": task_id,
                        "session_index": index,
                        "arm": arm,
                        "series_id": series_id(repository, arm, repeat),
                        **spec.identity(),
                    }
                )
    validate_series_schedule(rows, base_order=list(tasks_in_base_order))
    return rows


def require_conventions(root: Path, evaluation: str, caller: str) -> Path:
    try:
        return conventions_path(root, evaluation)
    except ConventionsMissing as error:
        raise Refused(f"{caller}: {error}") from None


def series_tasks(root: Path, evaluation: str, caller: str) -> list[dict]:
    tasks = profile_tasks(root, evaluation)
    if len(tasks) != SERIES_TASKS:
        raise Refused(
            f"{caller}: evals/{evaluation} has {len(tasks)} tasks; a series needs {SERIES_TASKS}"
        )
    return tasks


def round_up_10(amount: float) -> int:
    return int(math.ceil(amount / 10) * 10)


def dataset_url(lock: dict) -> str:
    """Where the suite lock's pinned public dataset is downloaded from."""
    dataset = lock["dataset"]
    return (
        f"https://huggingface.co/datasets/{dataset['repository']}/resolve/"
        f"{dataset['revision']}/{dataset['file']}"
    )


def dataset_rows(path: Path) -> list[dict]:
    """The records of a Parquet dataset file. pyarrow is in the repository venv the plan
    runs under; the controller never reads the dataset this way."""
    import pyarrow.parquet as parquet

    return parquet.read_table(path).to_pylist()


def gold_patches(root: Path, evaluation: str, dataset: Path) -> dict[int, dict[str, list[str]]]:
    """Each series task's reference patch as {path: [added lines]}, keyed by its
    position in the series. The records come from the suite lock's pinned dataset and
    its supplemental records, and each must match the lock's record hash."""
    profile = Path(root) / "examples/software_factory/evals" / evaluation
    lock = read(profile / "suite.lock.json")
    if hashlib.sha256(Path(dataset).read_bytes()).hexdigest() != lock["dataset"]["sha256"]:
        raise Refused(
            f"corrections plan: {dataset} is not the dataset evals/{evaluation} pins "
            f"({dataset_url(lock)})"
        )
    records = {row["instance_id"]: row for row in dataset_rows(dataset)}
    for supplemental in lock.get("supplemental_records", []):
        row = read(profile / supplemental["file"])
        records[row["instance_id"]] = row
    gold = {}
    for position, task in enumerate(lock["tasks"], start=1):
        row = records.get(task["task_id"])
        if row is None or digest(row) != task["record_sha256"]:
            raise Refused(
                f"corrections plan: the record of {task['task_id']} differs from the suite lock"
            )
        gold[position] = added_lines(row["patch"])
    return gold


def pairs_line(label: str, pairs) -> str:
    """`<label>: 2 (ERR-1→ERR-2, VER-1→VER-2)`, or `<label>: 0`."""
    names = ", ".join(f"{old}→{new}" for old, new in pairs)
    return f"{label}: {len(pairs)}" + (f" ({names})" if pairs else "")


def applicability_lines(conventions, gold: dict[int, dict[str, list[str]]]) -> list[str]:
    """One line per convention: the tasks it is active on and those whose reference
    patch exercises it, the first of which qualification runs on."""
    lines = []
    for c in conventions:
        last = min(c.until_task, SERIES_TASKS)
        applicable = [t for t in sorted(gold) if c.from_task <= t <= last and exercised(c, gold[t])]
        span = f"task {c.from_task}" if c.from_task == last else f"tasks {c.from_task}–{last}"
        replaces = f", replaces {c.replaces}" if c.replaces else ""
        tasks = ", ".join(map(str, applicable)) or "none"
        first = applicable[0] if applicable else "none"
        lines.append(
            f"  {c.id} ({span}{replaces}): applicable on {tasks}; first applicable task {first}"
        )
    return lines


def plan_lines(root: Path, args) -> list[str]:
    """What `corrections plan` prints: the attempts and the spend at the high figure.
    With `--dataset`, each convention's applicable tasks from the reference patches."""
    conventions = load_conventions(require_conventions(root, args.eval, "corrections plan"))
    tasks = series_tasks(root, args.eval, "corrections plan")
    slots = plan_series(
        [t["task_id"] for t in tasks], args.eval, args.repeats, repeats_from=args.repeats_from
    )
    lines = [
        f"corrections plan: {args.eval} | repeats {args.repeats_from}–{args.repeats - 1} | "
        f"{len(STUDY_ARMS)} arms × {SERIES_TASKS} tasks | {len(slots)} series attempts | "
        f"solver {SOLVER_MODEL}",
        pairs_line("replacement pairs", replacement_pairs(conventions)),
    ]
    qualifying = None
    if args.dataset:
        gold = gold_patches(root, args.eval, Path(args.dataset))
        # Refuses a replacement pair the reference patches cannot test.
        qualifying = qualification_plan(conventions, gold)
        lines += applicability_lines(conventions, gold)
    qualification = 0
    if args.qualified_from:
        earlier = earlier_launch(Path(args.qualified_from), args.repeats_from)
        lines.append(
            f"qualification: taken from {args.qualified_from}; it spent "
            f"${earlier['observed_spend_usd'] or 0:.2f}"
        )
    elif qualifying is not None:
        qualification = sum(count for _, _, count in qualifying)
        on_tasks = ", ".join(str(task) for task, arm, _ in qualifying if arm == "no-loom")
        lines.append(
            f"qualification: {qualification} single-process attempts (No Loom × 5 and the "
            f"oracle × 3 on tasks {on_tasks})"
        )
    else:
        # Without the reference patches each convention's first applicable task is at
        # most one task, so this is an upper bound.
        first_tasks = min(len(conventions), SERIES_TASKS)
        qualification = first_tasks * QUALIFY_ATTEMPTS_PER_TASK
        lines.append(
            f"qualification: at most {qualification} single-process attempts (No Loom × 5 and "
            f"the oracle × 3 on each convention's first applicable task); --dataset reads "
            f"the first applicable tasks from the suite lock's pinned dataset"
        )
    series_usd = len(slots) * PER_ATTEMPT_HIGH_USD
    qualification_usd = qualification * PER_ATTEMPT_HIGH_USD
    lines.append(
        f"spend at the high figure ${PER_ATTEMPT_HIGH_USD:.2f} per attempt: "
        f"series ${series_usd:,.2f}, "
        f"qualification ${qualification_usd:,.2f}, total ${series_usd + qualification_usd:,.2f}; "
        f"cap --max-spend-usd {args.max_spend_usd}"
    )
    lines.append(
        "planning figures: solver $1.5–3 per attempt, Loom roles $0.2–0.6 per session-memory "
        "or both attempt"
    )
    repeat_usd = REPEAT_ATTEMPTS * PER_ATTEMPT_HIGH_USD
    if float(args.max_spend_usd) < qualification_usd + repeat_usd:
        lines.append(
            "the cap holds less than qualification and one repeat "
            f"(${qualification_usd + repeat_usd:,.2f}); "
            "the launch would stop before its first series attempt"
        )
    return lines


# The attempts journal


class Journal:
    """attempts.jsonl: one row per attempt event, fsynced, never rewritten."""

    def __init__(self, path: Path):
        self.path = path

    def rows(self) -> list[dict]:
        return json_lines(self.path) if self.path.exists() else []

    def append(self, state: str, slot: dict, attempt: int = 1, **fields) -> dict:
        row = {
            "state": state,
            "order": slot.get("order"),
            "kind": slot.get("kind", "series"),
            "arm": slot.get("arm"),
            "task_id": slot.get("task_id"),
            "series_id": slot.get("series_id"),
            "repeat": slot.get("repeat"),
            "attempt": attempt,
            "ts": time.time(),
            **fields,
        }
        with self.path.open("a") as stream:
            stream.write(json.dumps(row, default=str) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return row


# Spend


def observed_spend(meter, journal_rows, *, per_attempt_high_usd: float) -> float:
    """Metered Loom spend, reservations in flight, and the solver's receipts in the
    journal, a missing receipt at the high figure. The solver calls Anthropic with its
    own key, so the gateway never sees its spend."""
    gateway = meter.summary()
    solver = sum(
        per_attempt_high_usd
        if row.get("generation_cost_usd") is None
        else row["generation_cost_usd"]
        for row in journal_rows
        if row["state"] in ATTEMPT_ENDS
    )
    return gateway["spent_usd"] + gateway["pending_reserved_usd"] + solver


def check_blocked(meter, journal, slot, attempt=1, *, result=None) -> None:
    """Stop on a blocked gateway. A trial not yet journaled (`result` given) is journaled
    first with its receipt, so its spend counts once and at its own figure."""
    if meter.blocked:
        if result is not None:
            journal.append(
                "gateway_blocked", slot, attempt, generation_cost_usd=result["generation_cost_usd"]
            )
        stop(journal, slot, "gateway_blocked", "Unsettled provider billing stops the cohort")


def check_meter(protocol, meter, journal, slot, attempt=1) -> None:
    """Before an attempt: stop on a blocked gateway, or when one more attempt would pass
    the cap, or a whole repeat before a repeat's first attempt (not its replay)."""
    check_blocked(meter, journal, slot)
    high = protocol["per_attempt_high_usd"]
    first_of_repeat = (
        attempt == 1
        and slot.get("kind", "series") == "series"
        and slot["order"] % REPEAT_ATTEMPTS == 0
    )
    needed = (REPEAT_ATTEMPTS if first_of_repeat else 1) * high
    spent = observed_spend(meter, journal.rows(), per_attempt_high_usd=high)
    if spent + needed > float(protocol["max_spend_usd"]):
        stop(
            journal,
            slot,
            "spend_cap",
            f"${spent:.2f} spent; the next {'repeat' if first_of_repeat else 'attempt'} "
            "could pass the cap",
        )


def stop(journal, slot, reason: str, detail: str = ""):
    journal.append("stopped", slot, reason=reason, detail=detail)
    raise CorrectionsStopped(reason)


# One trial's record


def process_usage(agent_dir: Path, streams) -> dict:
    """Cost and tokens over every `claude -p` process of the attempt. A resumed process
    reports its own token usage but the session's running total cost, so tokens add up
    and the cost is the last process's figure."""
    fields = {
        "model_input_tokens": 0,
        "model_output_tokens": 0,
        "model_total_tokens": 0,
        "model_uncached_input_tokens": 0,
        "model_cache_read_tokens": 0,
        "model_cache_write_tokens": 0,
        "model_cache_write_5m_tokens": 0,
        "model_cache_write_1h_tokens": 0,
    }
    from .native_metrics import cache_usage, number, reported_input

    totals = []
    for stream in streams:
        path = agent_dir / stream
        results = (
            [r for r in json_lines(path) if r.get("type") == "result"] if path.is_file() else []
        )
        last = results[-1] if results else {}
        usage = last.get("usage") if isinstance(last.get("usage"), dict) else {}
        cache = cache_usage(usage)
        incoming, outgoing = reported_input(usage, cache), number(usage.get("output_tokens"))
        values = {
            "model_input_tokens": incoming,
            "model_output_tokens": outgoing,
            "model_total_tokens": incoming + outgoing if None not in (incoming, outgoing) else None,
            "model_uncached_input_tokens": number(usage.get("input_tokens")),
            **{"model_" + key: value for key, value in cache.items()},
        }
        for key, value in values.items():
            fields[key] = None if fields[key] is None or value is None else fields[key] + value
        totals.append(number(last.get("total_cost_usd")))
    known = None not in totals and bool(totals)
    fields["generation_cost_usd"] = totals[-1] if known else None
    fields["process_costs_usd"] = (
        [round(b - a, 6) for a, b in zip([0.0, *totals[:-1]], totals, strict=True)]
        if known
        else None
    )
    return fields


def failure_kind(receipt: dict | None, plugin_loaded, slot: dict, agent_dir: Path) -> str | None:
    """How the agent run failed, or None when it completed (a verifier failure included)."""
    if slot["plugin"] and plugin_loaded is False:
        return "plugin_not_loaded"
    if not receipt or not receipt.get("run_completed"):
        return STEP_FAILURES.get((receipt or {}).get("step", "task"), "environment")
    for stream in receipt.get("streams", [FIRST_STREAM]):
        path = agent_dir / stream
        if not path.is_file() or not any(r.get("type") == "assistant" for r in json_lines(path)):
            return "early_exit"
    return None


def attempt_sessions(folder: Path, receipt: dict | None) -> list[str]:
    """Every session id the attempt may have written under: the receipt's `system/init`
    ids and the transcripts Claude Code left."""
    ids = list((receipt or {}).get("session_ids", []))
    ids += [p.stem for p in sorted((folder / "agent/sessions/projects").glob("*/*.jsonl"))]
    return list(dict.fromkeys(ids))


def series_fields(slot: dict, raw: dict, folder: Path) -> dict:
    """What the corrections study reads from a trial beyond Harbor's own record."""
    from .native_metrics import elapsed, initialization

    path = folder / "agent" / RECEIPT
    receipt = read(path) if path.is_file() else None
    plugin_loaded = initialization(folder)["loom_plugin_loaded"]
    kind = failure_kind(receipt, plugin_loaded, slot, folder / "agent")
    drain = (receipt or {}).get("capture_drain_s")
    agent_time = elapsed(raw.get("agent_execution"))
    fields = process_usage(folder / "agent", (receipt or {}).get("streams", [FIRST_STREAM]))
    fields.update(
        run_completed=bool(receipt and receipt.get("run_completed")),
        failure_step=(receipt or {}).get("step"),
        failure_kind=kind,
        verifier_failed=kind is None and raw.get("reward_valid") is not True,
        loom_plugin_loaded=plugin_loaded,
        processes=(receipt or {}).get("processes"),
        process_started=(receipt or {}).get("process_started", []),
        session_ids=attempt_sessions(folder, receipt),
        capture_drain_s=drain,
        duration_s=agent_time - (drain or 0) if agent_time is not None else None,
        trial=str(folder),
    )
    return fields


def result_record(slot: dict, raw: dict, folder: Path, *, model_id: str) -> dict:
    """Harbor's reward, verifier and timing (`study.result_record`) plus the series
    fields; a verifier-only failure reads `resolved: null`."""
    from . import study

    primary_slot = {
        **slot,
        "index_tier": None,
        "memory_enabled": STUDY_ARMS[slot["arm"]].memory_enabled,
    }
    record = study.result_record(primary_slot, raw, folder, task_kind="live", model_id=model_id)
    record.update(series_fields(slot, raw, folder))
    if record["verifier_failed"]:
        record["resolved"] = None
    return record


# Loom calls


class Controller:
    """The study's Loom calls, through the runtime's provisioner: tokens from its
    `mint` RPC and requests through its logged `_api`."""

    def __init__(self, runtime, org: str):
        self.runtime, self.org = runtime, org

    def call(self, operation: str, body: dict, token: str, *, pause=time.sleep) -> dict:
        """One Loom call; a read is tried again after a transient error, a write never."""
        retries = READ_TRIES - 1 if operation in READS else 0
        for retry in range(1, retries + 1):
            try:
                return self._call(operation, body, token)
            except Exception:  # noqa: BLE001 — a transient read error must not end the launch; the last try raises
                pause(READ_BACKOFF_S * retry)
        return self._call(operation, body, token)

    def _call(self, operation: str, body: dict, token: str) -> dict:
        event = self.runtime._api(operation, {"org": self.org, **body}, token, phase="corrections")
        return event["response"]

    def mint(self, name: str, roles: dict, subject: str | None = None) -> str:
        return self.runtime._mint(self.org, roles, name, subject=subject).read_text().strip()

    def register(self, namespace: str, *, recording: bool) -> None:
        """Register a private memory namespace and set its recording switch."""
        installer = self.runtime._mint_setup(self.org, [namespace], "corr-register-" + namespace)
        self.call(
            "namespace.register",
            {
                "namespace": namespace,
                "owner_email": "sa:setup-" + namespace,
                "kind": "memory",
                "visibility": "private",
                "join_policy": "closed",
            },
            installer.read_text().strip(),
        )
        admin = self.mint("corr-admin-" + namespace, {namespace: "admin"})
        self.call("conversation.set_logging", {"namespace": namespace, "enabled": recording}, admin)


def slot_token(controller, protocol, slot) -> str:
    """Mint the series subject's token for this slot and export it as the variable the
    job's plugin environment names."""
    from .native_environment import token_variable

    binding = binding_for(protocol, slot)
    token = controller.mint(
        f"series-{slot['order']:03d}", {binding["memory_namespace"]: "writer"}, series_subject(slot)
    )
    os.environ[token_variable(slot["order"])] = token
    return token


def open_series_namespace(controller, protocol, slot) -> dict:
    """Before a Loom series' first task: register its namespace, set recording for the
    arm, certify it empty, and return the first mark."""
    binding = binding_for(protocol, slot)
    namespace = binding["memory_namespace"]
    controller.register(namespace, recording=STUDY_ARMS[slot["arm"]].recording)
    reader = controller.mint(
        f"series-open-{slot['order']:03d}", {namespace: "viewer"}, series_subject(slot)
    )
    listing = controller.call(
        "memory.list", {"namespace": namespace, "agent": "*", "count_only": True}, reader
    )
    if listing.get("total") or listing.get("namespace_version"):
        raise PermissionError(f"Series namespace {namespace} is not empty")
    return {"batches": [], "namespace_version": ""}


def queue_status(controller, namespace, token) -> dict:
    return controller.call(
        "memory.extraction_status",
        {"namespace": namespace, "agent": "*", "limit": STATUS_LIMIT},
        token,
    )


def series_mark(controller, namespace, token) -> dict:
    """What the namespace holds after a completed slot: its batches and its newest version."""
    status = queue_status(controller, namespace, token)
    listing = controller.call(
        "memory.list", {"namespace": namespace, "agent": "*", "count_only": True}, token
    )
    return {
        "batches": sorted(batch["queue_id"] for batch in status["batches"]),
        "namespace_version": listing.get("namespace_version", ""),
    }


def session_turns(controller, namespace, sessions, token) -> list[dict]:
    """The recorded turns of the attempt's sessions, one per message id, in time order."""
    found = {}
    for session in dict.fromkeys(sessions):
        cursor = None
        while True:
            body = {"namespace": namespace, "agent": "*", "thread_id": session, "limit": 1000}
            page = controller.call(
                "conversation.list", {**body, **({"cursor": cursor} if cursor else {})}, token
            )
            for row in page["rows"]:
                found.setdefault(row["msg_id"], row)
            cursor = page.get("next_cursor")
            if not cursor:
                break
    return sorted(found.values(), key=lambda row: str(row["ts"]))


def recording_proof(turns, first_line: str, processes: int) -> bool:
    """The task prompt, exactly one correction prompt per resumed process, and a reply
    after the last of them. A prefix match, never a row count: process 1 alone sends
    up to 50 turns per Stop."""
    users = [(i, str(row["content"])) for i, row in enumerate(turns) if row["role"] == "user"]
    task = [i for i, text in users if text.startswith(first_line)]
    corrections = [i for i, text in users if text.startswith(CORRECTION_HEADER)]
    if not task or len(corrections) != processes - 1:
        return False
    last = corrections[-1] if corrections else task[0]
    return any(row["role"] == "assistant" for row in turns[last + 1 :])


def _epoch(value) -> float:
    if not value:
        return 0.0
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def names_session(hit: dict, session: str) -> bool:
    return hit.get("thread_id") == session or f"session:{session}#" in str(hit.get("ref", ""))


def reach_phrase(first_line: str, last_correction: str | None) -> str:
    """The first bullet of the last correction, else the task's first line, cut at a
    word boundary to 80 characters."""
    text = first_line
    if last_correction:
        bullets = [line[2:] for line in last_correction.splitlines() if line.startswith("- ")]
        text = bullets[0] if bullets else first_line
    if len(text) <= REACH_PHRASE_CHARS:
        return text
    return text[:REACH_PHRASE_CHARS].rsplit(" ", 1)[0]


async def wait_for_queue(
    controller, namespace, token, *, meter_check, sleep, clock
) -> tuple[dict, bool]:
    """Poll the extraction queue until nothing is pending; (last status, timed out)."""
    started = clock()
    while True:
        meter_check()
        status = queue_status(controller, namespace, token)
        if status["pending"] == 0:
            return status, False
        if clock() - started >= QUEUE_TIMEOUT_S:
            return status, True
        await sleep(POLL_S)


async def capture_barrier(controller, protocol, slot, result, token, *, meter_check, sleep, clock):
    """Wait until the attempt's capture is in the namespace, and prove it per process."""
    namespace = binding_for(protocol, slot)["memory_namespace"]
    arm = STUDY_ARMS[slot["arm"]]
    sessions, processes = result["session_ids"], result["processes"] or 1
    started = clock()
    status, timed_out = await wait_for_queue(
        controller, namespace, token, meter_check=meter_check, sleep=sleep, clock=clock
    )
    done = [b for b in status["batches"] if b["session_id"] in sessions and b["status"] == "done"]
    proofs = []
    if arm.session_memory:
        newest = max((_epoch(b.get("enqueued_at")) for b in done), default=0.0)
        proofs.append(len(done) >= processes and newest > result["process_started"][-1])
    turns = []
    if arm.recording:
        first_line = protocol["tasks"][slot["task_id"]]["instruction_first_line"]
        read_started, previous, proven = clock(), None, False
        while True:
            turns = session_turns(controller, namespace, sessions, token)
            proven = recording_proof(turns, first_line, processes)
            ids = [row["msg_id"] for row in turns]
            if proven or ids == previous or clock() - read_started >= TURNS_TIMEOUT_S:
                break
            previous = ids
            meter_check()
            await sleep(POLL_S)
        proofs.append(proven)
    return {
        "missing": timed_out or not all(proofs),
        "captured_batches": len(done),
        "captured_memories": sum(b.get("written") or 0 for b in done),
        "captured_turns": len(turns) if arm.recording else None,
        "capture_wait_s": round(clock() - started, 3),
        "reach": None,
        "reach_phrase": None,
    }


def next_slot(protocol, slot) -> dict | None:
    return next(
        (
            s
            for s in protocol["schedule"]
            if s["series_id"] == slot["series_id"]
            and s["session_index"] == slot["session_index"] + 1
        ),
        None,
    )


def check_reach(controller, protocol, slot, result, tokens) -> tuple[bool, bool]:
    """With the next slot's token (minted now; that slot uses it), whether the series
    can read this attempt's last session, and whether a phrase of it is found."""
    following = next_slot(protocol, slot)
    tokens[following["order"]] = slot_token(controller, protocol, following)
    namespace = binding_for(protocol, slot)["memory_namespace"]
    session = result["session_ids"][-1] if result["session_ids"] else ""
    body = {
        "namespace": namespace,
        "agent": "*",
        "thread_id": session,
        "search_mode": "lexical",
        "namespace_scope": "this",
        "top_k": 1,
    }
    hits = controller.call("conversation.search", body, tokens[following["order"]])["hits"]
    phrase = reach_phrase(
        protocol["tasks"][slot["task_id"]]["instruction_first_line"], result.get("last_correction")
    )
    phrased = controller.call(
        "conversation.search", {**body, "phrase": phrase}, tokens[following["order"]]
    )["hits"]
    return any(names_session(h, session) for h in hits), any(
        names_session(h, session) for h in phrased
    )


async def failed_attempt_reached(
    controller, protocol, slot, result, mark, token, *, barrier_ran, meter_check, sleep, clock
):
    """What a failed Loom attempt left in the namespace, or None when nothing did: a new
    batch, a moved namespace version or a recorded turn of one of its sessions."""
    namespace = binding_for(protocol, slot)["memory_namespace"]
    if not barrier_ran:
        await wait_for_queue(
            controller, namespace, token, meter_check=meter_check, sleep=sleep, clock=clock
        )
    for read_index in range(2):
        if read_index:
            await sleep(POLL_S)
        now = series_mark(controller, namespace, token)
        threads = [
            s
            for s in result["session_ids"]
            if controller.call(
                "conversation.list",
                {"namespace": namespace, "agent": "*", "thread_id": s, "limit": 1},
                token,
            )["rows"]
        ]
        batches = [q for q in now["batches"] if q not in mark["batches"]]
        if batches or threads or now["namespace_version"] != mark["namespace_version"]:
            return {
                "batches": batches,
                "namespace_version": [mark["namespace_version"], now["namespace_version"]],
                "threads": threads,
            }
    return None


# Billing


async def bill(
    protocol, journal, entry, *, loader=load_ledger, sleep=asyncio.sleep, clock=time.monotonic
):
    """Save a completed attempt's ledger rows and audit every completed attempt. A
    session-memory attempt waits until the queue's rows cover its captured batches and
    two reads agree; a No Loom attempt needs no read."""
    slot = protocol["schedule"][entry["order"]]
    observed, failure = None, None
    if slot["plugin"]:
        want = entry["result"].get("captured_batches") or 0
        started, previous = clock(), None
        while True:
            try:
                observed = await asyncio.to_thread(loader, protocol, entry["binding"])
            except Exception as error:  # noqa: BLE001 — an unreadable ledger leaves this attempt's billing unknown; the run goes on
                observed, failure = None, error
                break
            rows = sum(1 for row in observed["events"] if extraction_row(row))
            if not slot["session_memory"] or (rows >= want and same_rows(observed, previous)):
                break
            if clock() - started >= BILL_TIMEOUT_S:
                observed = None
                break
            previous = observed
            await sleep(BILL_POLL_S)

    def this_attempt(_protocol, binding):
        # A billed earlier attempt is read from provider-ledger.json; one left unknown
        # is read again, and its rows may have arrived since.
        if binding != entry["binding"]:
            return loader(_protocol, binding)
        if failure is not None:
            raise failure
        if observed is None:
            raise ExtractionRowsMissing("extraction_rows_missing")
        return observed

    return await asyncio.to_thread(
        audit_provider_costs, protocol, completed_entries(journal), ledger_loader=this_attempt
    )


def same_rows(observed, previous) -> bool:
    """Two ledger reads hold the same rows; the statement sets no order."""
    if previous is None:
        return False
    written = observed.get("memory_rows_written"), previous.get("memory_rows_written")
    return written[0] == written[1] and sorted(
        json.dumps(row, sort_keys=True, default=str) for row in observed["events"]
    ) == sorted(json.dumps(row, sort_keys=True, default=str) for row in previous["events"])


def completed_entries(journal) -> list[dict]:
    """One billing entry per completed series attempt: its order, record and binding."""
    return [
        {"order": row["order"], "result": row["result"], "binding": row["binding"]}
        for row in journal.rows()
        if row["state"] == "completed" and row["kind"] == "series"
    ]


# The series loop


def infra_or_missing(result, capture) -> str | None:
    if result["failure_kind"]:
        return "infra_failed"
    if capture and capture["missing"]:
        return "capture_missing"
    return None


async def run(
    protocol_path: Path,
    *,
    meter,
    controller,
    run_trial=None,
    count_tokens=None,
    loader=load_ledger,
    sleep=asyncio.sleep,
    clock=time.monotonic,
    isolate_cache=True,
) -> dict:
    """Run the schedule's slots in order; a stop raises CorrectionsStopped."""
    protocol = read(protocol_path)
    output = Path(protocol["output_root"])
    journal = Journal(output / JOURNAL)
    run_trial = run_trial or harbor_trial
    count_tokens = count_tokens or (
        lambda text: anthropic_token_count(text, protocol["solver_model"])
    )
    if hashlib.sha256((output / QUALIFIED).read_bytes()).hexdigest() != qualified_sha256(
        Path(protocol["launch_output"])
    ):
        raise Refused(f"series: {output / QUALIFIED} differs from its qualify receipt")
    conventions, gold = qualified_conventions(protocol), protocol["gold_added"]
    broken: dict[str, str] = {}
    marks: dict[str, dict] = {}
    tokens: dict[int, str] = {}
    plugin_misses = 0
    for slot in protocol["schedule"]:
        # A withheld slot spends nothing, so the cap is read only for a slot that runs.
        if slot["series_id"] in broken:
            journal.append("withheld", slot, reason=broken[slot["series_id"]])
            continue
        check_meter(protocol, meter, journal, slot)
        if slot["plugin"] and slot["session_index"] == 1:
            marks[slot["series_id"]] = open_series_namespace(controller, protocol, slot)
        binding = binding_for(protocol, slot)
        outcome, result, capture, found = "series_broken", None, None, None
        for attempt in (1, 2):
            if attempt == 2:
                check_meter(protocol, meter, journal, slot, attempt)
            token = tokens.pop(slot["order"], None) or (
                slot_token(controller, protocol, slot) if slot["plugin"] else None
            )
            started = journal.append("started", slot, attempt)["ts"]
            result = await run_trial(protocol, slot, attempt)
            # The billing window ends with the trial: the harness's own reads below (the
            # barrier, the mark, the reach check) use the series subject too, so they
            # start once the window's last second has passed.
            window = [int(started), int(time.time()) + 1]
            finished = clock()
            if slot["plugin"]:
                await sleep(max(0.0, window[1] - time.time()))
            check_blocked(meter, journal, slot, attempt, result=result)
            if slot["plugin"]:
                plugin_misses = (
                    plugin_misses + 1 if result["failure_kind"] == "plugin_not_loaded" else 0
                )
                if plugin_misses >= 2:
                    journal.append(
                        "infra_failed",
                        slot,
                        attempt,
                        failure_kind="plugin_not_loaded",
                        generation_cost_usd=result["generation_cost_usd"],
                    )
                    stop(
                        journal,
                        slot,
                        "plugin_not_loaded",
                        "Two Loom attempts in a row ran without the plugin",
                    )
            capture = None
            if not result["failure_kind"] and STUDY_ARMS[slot["arm"]].memory_enabled:
                capture = await capture_barrier(
                    controller,
                    protocol,
                    slot,
                    result,
                    token,
                    meter_check=partial(
                        check_blocked, meter, journal, slot, attempt, result=result
                    ),
                    sleep=sleep,
                    clock=clock,
                )
            failed = infra_or_missing(result, capture)
            if failed is None:
                outcome = "completed"
                break
            journal.append(
                failed,
                slot,
                attempt,
                failure_kind=result["failure_kind"] or "capture_missing",
                generation_cost_usd=result["generation_cost_usd"],
                result=result,
                capture=capture,
            )
            if attempt == 1 and slot["plugin"]:
                found = await failed_attempt_reached(
                    controller,
                    protocol,
                    slot,
                    result,
                    marks[slot["series_id"]],
                    token,
                    barrier_ran=capture is not None,
                    # The failed attempt is journaled already: a stop here adds no row.
                    meter_check=partial(check_blocked, meter, journal, slot, attempt),
                    sleep=sleep,
                    clock=clock,
                )
                if found:
                    journal.append("tainted_replay", slot, attempt, found=found)
                    outcome = "tainted_replay"
                    break
        if outcome != "completed":
            broken[slot["series_id"]] = outcome
            journal.append("withheld", slot, reason=outcome, found=found)
            continue
        if slot["arm"] == "session-memory" and next_slot(protocol, slot):
            capture["reach"], capture["reach_phrase"] = check_reach(
                controller, protocol, slot, result, tokens
            )
        receipt = read(Path(result["trial"]) / "agent" / RECEIPT)
        observed = observe_attempt(
            Path(result["trial"]) / "agent",
            receipt,
            conventions,
            gold[slot["task_id"]],
            plugin=slot["plugin"],
            count_tokens=count_tokens,
        )
        result.update(capture or {})
        mark = (
            series_mark(controller, binding["memory_namespace"], token) if slot["plugin"] else None
        )
        if mark is not None:
            marks[slot["series_id"]] = mark
        binding = {**binding, "attempt_window": window, "session_ids": result["session_ids"]}
        journal.append(
            "completed",
            slot,
            attempt,
            generation_cost_usd=result["generation_cost_usd"],
            verifier_failed=result["verifier_failed"],
            replayed=attempt == 2,
            result=result,
            observed=observed,
            mark=mark,
            binding=binding,
            corrected_any=sorted(receipt.get("corrections", [])),
            round1_diff=(receipt.get("rounds") or [{}])[0].get(
                "diff", (receipt.get("final") or {}).get("diff", "")
            ),
        )
        await bill(
            protocol,
            journal,
            {"order": slot["order"], "result": result, "binding": binding},
            loader=loader,
            sleep=sleep,
            clock=clock,
        )
        if capture and capture["reach"] is False:
            stop(journal, slot, "reach", "The next task could not read this attempt's session")
        if isolate_cache:
            # Every attempt starts with the provider's prompt cache cleared.
            await sleep(max(0.0, observed_cache_ttl_s(result) - (clock() - finished)))
    journal.append("finished", {"kind": "launch"})
    return export(protocol, meter=meter)


async def harbor_trial(protocol, slot, attempt, *, task_dir=None, correction_rounds=None) -> dict:
    """One Harbor job of one trial, read through `result_record`."""
    from harbor.job import Job
    from harbor.models.job.config import JobConfig

    output = Path(protocol["output_root"])
    order = slot["order"] if slot["order"] is not None else 0
    name = (
        f"{slot.get('kind', 'series')}-{order:03d}-{slot['arm']}-a{attempt}-{uuid.uuid4().hex[:6]}"
    )
    config = JobConfig.model_validate(
        job_config(protocol, slot, name, task_dir=task_dir, correction_rounds=correction_rounds)
    )
    job = await Job.create(config)
    await job.run()
    trials = [p for p in (output / "jobs" / name).iterdir() if (p / "result.json").is_file()]
    if len(trials) != 1:
        raise RuntimeError(f"Job {name} left {len(trials)} trial results")
    return result_record(
        slot, read(trials[0] / "result.json"), trials[0], model_id=protocol["solver_model"]
    )


def job_config(protocol, slot, name, *, task_dir=None, correction_rounds=None) -> dict:
    from .native_environment import PROXY_ENV, claude_code_options, plugin_env

    solver = protocol["solver"]
    # Qualification reads every convention; the series only the ones that qualified.
    series = slot.get("kind", "series") == "series"
    kwargs = {
        **claude_code_options(solver),
        "conventions_path": str(Path(protocol["output_root"]) / QUALIFIED_CONVENTIONS)
        if series
        else protocol["conventions"]["path"],
        "task_index": slot["session_index"],
        "plugin": slot["plugin"],
    }
    if correction_rounds is not None:
        kwargs["correction_rounds"] = correction_rounds
    env = {**PROXY_ENV, **(plugin_env(protocol, slot) if series else {})}
    return {
        "job_name": name,
        "jobs_dir": str(Path(protocol["output_root"]) / "jobs"),
        "n_attempts": 1,
        "n_concurrent_trials": 1,
        "retry": {"max_retries": 0},
        "environment": {
            "type": "docker",
            "delete": True,
            "extra_docker_compose": [protocol["sandbox_policy"]],
        },
        "agents": [
            {
                "import_path": AGENT,
                "model_name": protocol["solver_model"],
                "kwargs": kwargs,
                "override_setup_timeout_sec": float("inf"),
                "env": env,
            }
        ],
        "tasks": [{"path": task_dir or protocol["task_dirs"][slot["task_id"]][slot["arm"]]}],
        "quiet": True,
    }


def anthropic_token_count(text: str, model: str) -> int | None:
    """The free count_tokens endpoint's figure for the text the hooks injected."""
    import httpx

    try:
        response = httpx.post(
            "https://api.anthropic.com/v1/messages/count_tokens",
            headers={
                "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                "anthropic-version": "2023-06-01",
            },
            json={"model": model, "messages": [{"role": "user", "content": text}]},
            timeout=30,
        )
        response.raise_for_status()
        return int(response.json()["input_tokens"])
    except Exception:  # noqa: BLE001 — an uncounted primer is a null figure, never a failed attempt
        return None


def qualified_conventions(protocol):
    conventions = load_conventions(Path(protocol["conventions"]["path"]))
    kept = set(read(Path(protocol["output_root"]) / QUALIFIED)["kept"])
    return tuple(c for c in conventions if c.id in kept)


def write_qualified_conventions(protocol) -> Path:
    """The conventions file the series agents check: the launch's file with only the
    kept conventions. A replacement pair qualifies whole (`partner_dropped`), so every
    kept `replaced_by` names a kept convention and the file loads."""
    output = Path(protocol["output_root"])
    kept = set(read(output / QUALIFIED)["kept"])
    if not kept:
        raise Refused("qualify: no convention qualified; the series would correct nothing")
    data = read(protocol["conventions"]["path"])
    data["conventions"] = [entry for entry in data["conventions"] if entry["id"] in kept]
    path = output / QUALIFIED_CONVENTIONS
    write(path, data)
    load_conventions(path)
    return path


# Export, preserve, relaunch


def slot_states(protocol, rows) -> dict[int, dict]:
    """Each slot's final journal row: completed or withheld."""
    final = {}
    for row in rows:
        if row["kind"] == "series" and row["state"] in ("completed", "withheld"):
            final[row["order"]] = row
    return final


def ledger_rows(protocol, completed: list[dict], conventions, costs: dict) -> list[dict]:
    """One row per completed attempt of a kept series, in session order, with the
    figures that read the series' earlier tasks."""
    pairs = bool(replacement_pairs(conventions))
    rows, corrected_before = [], set()
    for row in sorted(completed, key=lambda r: protocol["schedule"][r["order"]]["session_index"]):
        slot = protocol["schedule"][row["order"]]
        result, observed = row["result"], row["observed"]
        proof = costs.get(str(row["order"]), {})
        states = (
            replacement_states(
                conventions,
                slot["session_index"],
                added_lines(row["round1_diff"]),
                protocol["gold_added"][slot["task_id"]],
                frozenset(corrected_before),
            )
            if pairs
            else None
        )
        loom_cost = proof.get("loom_provider_cost_usd")
        solver_cost = result.get("generation_cost_usd")
        rows.append(
            {
                "session_id": (result.get("session_ids") or [None])[0],
                "agent": "claude-code",
                "arm": slot["arm"],
                "item": f"{slot['repository']}:{slot['task_id']}",
                "repository": slot["repository"],
                "repeat": slot["repeat"],
                "session_index": slot["session_index"],
                "series_id": slot["series_id"],
                "resolved": result.get("resolved"),
                "verifier_failed": result.get("verifier_failed"),
                "cost_usd": solver_cost + loom_cost
                if None not in (solver_cost, loom_cost)
                else None,
                "duration_s": result.get("duration_s"),
                "loom_provider_cost_usd": loom_cost,
                "loom_extraction_cost_usd": proof.get("loom_extraction_cost_usd"),
                "loom_extraction_input_tokens": proof.get("loom_extraction_input_tokens"),
                "loom_extraction_output_tokens": proof.get("loom_extraction_output_tokens"),
                "corrections": observed["corrections"],
                "repeat_corrections": len(set(observed["corrected"]) & corrected_before),
                "stale_rule_corrections": None
                if states is None
                else sum(s == "stale" for s in states.values()),
                "old_rule_carried": None
                if states is None
                else sum(s == "carried" for s in states.values()),
                "replacement_states": states,
                "residual_violations": observed["residual_violations"],
                "applicable": observed["applicable"],
                "delivered": observed["delivered"],
                "followed": observed["followed"],
                "injected_tokens": observed["injected_tokens"],
                "attention_items": observed["attention_items"],
                "loom_relayed_questions": observed["loom_relayed_questions"],
                "loom_hook_turns": observed["loom_hook_turns"],
                "loom_initiated_turns": observed["loom_initiated_turns"],
                "replayed": row["replayed"],
                "loom_plugin_loaded": result.get("loom_plugin_loaded"),
                "processes": result.get("processes"),
                "process_costs_usd": result.get("process_costs_usd"),
                "capture_drain_s": result.get("capture_drain_s"),
                "capture_wait_s": result.get("capture_wait_s"),
                "captured_batches": result.get("captured_batches"),
                "captured_memories": result.get("captured_memories"),
                "captured_turns": result.get("captured_turns"),
                "reach": result.get("reach"),
                "reach_phrase": result.get("reach_phrase"),
            }
        )
        corrected_before |= set(row["corrected_any"])
    return rows


def export(protocol: dict, *, meter=None) -> dict:
    """ledger.jsonl and corrections-summary.json, whole finished repeats only."""
    output = Path(protocol["output_root"])
    launch_output = Path(protocol["launch_output"])
    rows = Journal(output / JOURNAL).rows()
    final = slot_states(protocol, rows)
    stops = [row["reason"] for row in rows if row["state"] == "stopped"]
    finished = any(row["state"] == "finished" for row in rows)
    stop_reason = stops[-1] if stops else (None if finished else "interrupted")
    repeats = sorted({slot["repeat"] for slot in protocol["schedule"]})
    kept = []
    for repeat in repeats:
        if not all(
            slot["order"] in final for slot in protocol["schedule"] if slot["repeat"] == repeat
        ):
            break
        kept.append(repeat)
    next_repeat = protocol["repeats_from"] + len(kept)
    withheld, by_series = [], {}
    for slot in protocol["schedule"]:
        by_series.setdefault(slot["series_id"], []).append(slot)
    completed_by_series = {}
    for sid, slots in by_series.items():
        repeat = slots[0]["repeat"]
        done = [
            final[s["order"]]
            for s in slots
            if final.get(s["order"], {}).get("state") == "completed"
        ]
        reasons = [
            final[s["order"]]["reason"]
            for s in slots
            if final.get(s["order"], {}).get("state") == "withheld"
        ]
        if repeat not in kept:
            withheld.append(
                {
                    "series_id": sid,
                    "reason": "interrupted",
                    "stop_reason": stop_reason,
                    "completed_tasks": len(done),
                }
            )
        elif reasons:
            found = next(
                (
                    final[s["order"]].get("found")
                    for s in slots
                    if final.get(s["order"], {}).get("found")
                ),
                None,
            )
            withheld.append(
                {
                    "series_id": sid,
                    "reason": reasons[0],
                    "completed_tasks": len(done),
                    **({"found": found} if found else {}),
                }
            )
        else:
            completed_by_series[sid] = done
    qualified_path = output / QUALIFIED
    qualified = (
        read(qualified_path)
        if qualified_path.exists()
        else {"kept": [], "replacement_pairs_qualified": []}
    )
    conventions = qualified_conventions(protocol) if qualified_path.exists() else ()
    costs_path = output / "provider-costs.json"
    costs = read(costs_path)["attempts"] if costs_path.exists() else {}
    ledger = [
        r
        for sid in completed_by_series
        for r in ledger_rows(protocol, completed_by_series[sid], conventions, costs)
    ]
    series_rows = [r for r in rows if r["kind"] == "series"]
    spend = (
        observed_spend(meter, rows, per_attempt_high_usd=protocol["per_attempt_high_usd"])
        if meter
        else None
    )
    summary = {
        "run_id": protocol["run_id"],
        "repository": protocol["repository"],
        "solver_model": protocol["solver_model"],
        "claude_code_version": protocol["solver"]["version"],
        "corrections_min_effect": protocol["corrections_min_effect"],
        "repeats_from": protocol["repeats_from"],
        "repeats": protocol["repeats"],
        "kept_repeats": kept,
        "next_repeat": next_repeat,
        "stop_reason": stop_reason,
        "relaunch_of": protocol.get("relaunch_of"),
        "observed_spend_usd": spend,
        "withheld": withheld,
        "attrition": attrition(protocol, withheld, ledger),
        "failures": failure_counts(series_rows),
        "replacement_pairs_qualified": qualified["replacement_pairs_qualified"],
        **stale_summary(ledger, qualified),
    }
    summary["relaunch_command"] = relaunch_command(
        summary, read(launch_output / "launch.json"), launch_output
    )
    with (launch_output / LEDGER).open("w") as stream:
        stream.writelines(json.dumps(row) + "\n" for row in ledger)
    write(launch_output / SUMMARY, summary)
    return summary


def attrition(protocol, withheld, ledger) -> dict:
    out = {}
    for arm in STUDY_ARMS:
        planned = {s["series_id"] for s in protocol["schedule"] if s["arm"] == arm}
        reasons = [w["reason"] for w in withheld if w["series_id"] in planned]
        out[arm] = {
            "series_planned": len(planned),
            "series_kept": len({r["series_id"] for r in ledger if r["arm"] == arm}),
            "tainted_replay": reasons.count("tainted_replay"),
            "series_broken": reasons.count("series_broken"),
            "interrupted": reasons.count("interrupted"),
            "verifier_failed": sum(1 for r in ledger if r["arm"] == arm and r["verifier_failed"]),
        }
    return out


def stale_summary(ledger, qualified) -> dict:
    if not qualified["replacement_pairs_qualified"]:
        return {
            "stale_rule_corrections": None,
            "stale_rule_tested": None,
            "old_rule_carried": None,
            "stale_rule_status": "not measured: no replacement pair qualified",
        }
    states = {
        arm: [
            s for r in ledger if r["arm"] == arm for s in (r["replacement_states"] or {}).values()
        ]
        for arm in STUDY_ARMS
    }
    return {
        "stale_rule_corrections": {arm: s.count("stale") for arm, s in states.items()},
        "stale_rule_tested": {
            arm: s.count("stale") + s.count("current") for arm, s in states.items()
        },
        "old_rule_carried": {arm: s.count("carried") for arm, s in states.items()},
    }


def relaunch_command(summary: dict, launch: dict, output: Path) -> str | None:
    """The command that runs the repeats this launch did not keep, every value filled in.
    After a pilot that ran to its end, the repeats are the suggested count: enough for 5
    kept series per Loom arm at the pooled failure rate."""
    repeats = launch["repeats"]
    if summary["stop_reason"] is None and repeats < SERIES_REPEATS:
        failures = summary["failures"]
        attempts = sum(failures[arm]["attempts"] for arm in LOOM_ARMS)
        rate = sum(failures[arm]["failed"] for arm in LOOM_ARMS) / attempts if attempts else 0.0
        # Every Loom attempt failing leaves no rate to plan from: keep the default.
        kept_share = (1 - rate) ** SERIES_TASKS
        repeats = (
            max(SERIES_REPEATS, round(SERIES_REPEATS / kept_share))
            if kept_share
            else SERIES_REPEATS
        )
    start = summary["next_repeat"]
    if start >= repeats:
        return None
    attempts = (repeats - start) * REPEAT_ATTEMPTS
    if (output / "corrections" / QUALIFIED).is_file():
        reuse = f"--repeats-from {start} --qualified-from {output} "
    else:
        # Stopped before qualification finished: a fresh launch qualifies again.
        reuse = ""
        attempts += SERIES_TASKS * QUALIFY_ATTEMPTS_PER_TASK
    cap = round_up_10(attempts * PER_ATTEMPT_HIGH_USD)
    return (
        "python3 -m examples.software_factory run "
        f"--eval {launch['evaluation']} --study corrections --repeats {repeats} {reuse}"
        f"--max-spend-usd {cap} --output {output}-r{start}"
    )


def preserve(output: Path, meter=None, *, loader=load_ledger) -> dict | None:
    """In one_shot's `finally`, before the runtime cleanup: bill what is not billed,
    export whole repeats, record the summary's hash and print the relaunch lines."""
    path = output / "corrections/protocol.json"
    if not path.is_file():
        return None
    protocol = read(path)
    receipt = {"captured": True}
    try:
        journal = Journal(Path(protocol["output_root"]) / JOURNAL)
        audit_provider_costs(protocol, completed_entries(journal), ledger_loader=loader)
    except Exception as error:  # noqa: BLE001 — evidence failure must not skip resource cleanup
        receipt = {"captured": False, "error_type": type(error).__name__}
    summary = export(protocol, meter=meter)
    receipt["corrections_summary_sha256"] = hashlib.sha256(
        (output / SUMMARY).read_bytes()
    ).hexdigest()
    write(output / "ledger-preservation.json", receipt)
    for line in summary_lines(summary):
        print(line, flush=True)
    return summary


# Prepare and qualify (Harbor and Docker)


def check_models(source_root: Path, output: Path, model: str) -> None:
    """Refuse unless every server LLM role the runtime loads runs the solver's model."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "PYTHONPATH": str(source_root),
        "LOOM_SETTINGS_FILE": str(output / "runtime-config/settings.json"),
        "LOOM_ENV_FILE": str(output / "runtime-config/repos.env"),
    }
    python = os.environ.get("FACTORY_LOOM_PYTHON", sys.executable)
    command = [python, "-m", "bench.models_used", "--check-model", model, "--exempt", "assistant_"]
    result = subprocess.run(
        command, cwd=source_root, env=env, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise Refused("prepare: " + (result.stdout + result.stderr).strip())


def node_version(image: str) -> str:
    """`node --version` in the built image, run without a network."""
    return subprocess.run(
        ["docker", "run", "--rm", "--network=none", "--entrypoint", "node", image, "--version"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def build_plugin_image(
    study_output: Path, task_id: str, baseline: str, source_root: Path, build_owned_image
) -> dict:
    """The No Loom agent image plus node and the plugin checkout, readable by `agent`,
    and the node version it carries. Nothing goes into a home directory: Harbor gives
    each run its own config dir."""
    from . import study

    folder = study_output / "corrections-builds" / task_id
    folder.mkdir(parents=True)
    shutil.copytree(
        source_root / "integrations/claude-code-plugin",
        folder / "loom-plugin",
        ignore=shutil.ignore_patterns("tests", "evals", "node_modules"),
    )
    reference = study._inspect_image(baseline)["RepoTags"][0]
    (folder / "Dockerfile").write_text(
        f"FROM {reference}\nUSER root\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends nodejs "
        "&& rm -rf /var/lib/apt/lists/* && node --version\n"
        "COPY loom-plugin /opt/loom-src/integrations/claude-code-plugin\n"
        "RUN chmod -R a+rX /opt/loom-src\nUSER agent\n"
    )
    image = study._build_runtime(folder, build_owned_image, network="default")
    version = node_version(image)
    if int(version.lstrip("v").split(".")[0]) < NODE_MAJOR_MIN:
        raise Refused(
            f"prepare: the plugin image for {task_id} has node {version}; "
            f"the plugin needs Node {NODE_MAJOR_MIN} or later"
        )
    return {"image": image, "node_version": version}


def stage_tasks(study_plan: dict, output: Path, images: dict, protocol: dict) -> dict:
    """One Harbor task directory per (task, arm), from the study's No Loom slot."""
    from .native_environment import agent_settings

    root = Path(study_plan["output_root"])
    dirs = {}
    for task_id in protocol["tasks"]:
        source = next(
            root / "tasks" / f"slot-{s['order']:02d}"
            for s in study_plan["schedule"]
            if s["task_id"] == task_id and s["mode"] == "baseline"
        )
        dirs[task_id] = {}
        for arm, spec in STUDY_ARMS.items():
            target = output / "tasks" / task_id / arm
            shutil.copytree(source, target)
            if spec.plugin:
                toml = (target / "task.toml").read_text()
                agent = toml[toml.index("[agent]") : toml.index("[environment]")]
                no_loom_image = study_plan["harbor_images"][task_id]["agent"]["baseline"]
                toml = toml.replace(agent, agent_settings(protocol, {"mode": spec.mode}), 1)
                plugin_image = images[task_id]["image"]
                toml = toml.replace(json.dumps(no_loom_image), json.dumps(plugin_image), 1)
                (target / "task.toml").write_text(toml)
            dirs[task_id][arm] = str(target)
    return dirs


def gold_added(study_plan: dict, task_ids) -> dict:
    """The reference patch's added lines per task: what makes a convention applicable."""
    rows = {row["instance_id"]: row for row in read(study_plan["reference_controls_file"])}
    return {task_id: added_lines(rows[task_id]["patch"]) for task_id in task_ids}


def check_base_order(study_plan: dict, task_ids) -> None:
    """The suite lock's order must be base-commit order: commit times never go back."""
    root = Path(study_plan["output_root"])
    times = []
    for task_id in task_ids:
        workspace = root / "builds" / task_id / "agent/workspace"
        stamp = subprocess.run(
            ["git", "-C", str(workspace), "log", "-1", "--format=%ct"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        times.append(int(stamp.strip()))
    if times != sorted(times):
        raise Refused("prepare: the profile's tasks are not in base-commit order")


def capture_preflight(
    controller, protocol, *, loader=load_ledger, sleep=time.sleep, clock=time.monotonic
) -> dict:
    """Prove, before any attempt, that a deferred capture is replayed, billed and
    readable by a second token of the same subject in a recording-off namespace."""
    probe = f"corr-probe-{protocol['run_id'][:8]}"
    subject = f"sa:series-probe-{protocol['run_id'][:8]}"
    session = f"probe-{uuid.uuid4().hex[:8]}"
    controller.register(probe, recording=False)
    token = controller.mint("corr-probe-1", {probe: "writer"}, subject)
    started = int(time.time())
    queued = controller.call(
        "memory.set_from_messages",
        {
            "namespace": probe,
            "agent": "claude-code",
            "session_id": session,
            "defer": True,
            "messages": PROBE_MESSAGES,
        },
        token,
    )
    begun, batch = clock(), {}
    while clock() - begun < 120:
        status = controller.call(
            "memory.extraction_status",
            {"namespace": probe, "agent": "*", "queue_id": queued["queue_id"]},
            token,
        )
        batch = next(iter(status["batches"]), {})
        if batch.get("status") in ("done", "failed"):
            break
        sleep(5)
    if batch.get("status") == "failed":
        raise Refused(f"capture preflight: the deferred batch failed: {batch.get('last_error')}")
    if batch.get("status") != "done":
        raise Refused(
            "capture preflight: the deferred batch never ran; the runtime's memory loop is not "
            "replaying the extraction queue"
        )
    binding = {
        "org": controller.org,
        "token_subject": subject,
        "memory_namespace": probe,
        "attempt_window": [started, int(time.time()) + 60],
        "session_ids": [session],
    }
    begun, billed = clock(), []
    while clock() - begun < 30:
        billed = [
            row
            for row in loader(protocol, binding)["events"]
            if extraction_row(row)
            and row.get("kind") == "worker"
            and row.get("session_id") == session
        ]
        if billed:
            break
        sleep(2)
    if not billed:
        raise Refused(
            "capture preflight: the runtime's memory loop writes no cost events; "
            "extraction would be unbilled"
        )
    second = controller.mint("corr-probe-2", {probe: "writer"}, subject)
    hits = controller.call(
        "conversation.search",
        {
            "namespace": probe,
            "agent": "*",
            "thread_id": session,
            "search_mode": "lexical",
            "namespace_scope": "this",
            "top_k": 1,
        },
        second,
    )["hits"]
    if not any(names_session(hit, session) for hit in hits):
        raise Refused(
            "capture preflight: a second token of the same subject cannot read the evidence turn; "
            "the server must return a writer's own evidence turns in a namespace "
            "whose recording is off"
        )
    return {
        "namespace": probe,
        "session_id": session,
        "queue_id": queued["queue_id"],
        "billed_rows": len(billed),
    }


def prepare(
    study_protocol: Path,
    output: Path,
    *,
    launch: dict,
    source_root: Path,
    controller_for,
    build_owned_image,
    loader=load_ledger,
) -> Path:
    """Freeze the corrections protocol beside the study's prepared images and tasks:
    the plugin images, one task directory per (task, arm), the schedule and the capture
    preflight's receipt."""
    evaluation = launch["evaluation"]
    conventions_file = require_conventions(source_root, evaluation, "prepare")
    tasks = series_tasks(source_root, evaluation, "prepare")
    task_ids = [t["task_id"] for t in tasks]
    repeats_from = launch.get("repeats_from", 0)
    earlier = launch.get("qualified_from")
    relaunch_of = None
    if earlier:
        summary = earlier_launch(Path(earlier), repeats_from)
        relaunch_of = {
            "run_id": summary["run_id"],
            "corrections_summary_sha256": hashlib.sha256(
                (Path(earlier) / SUMMARY).read_bytes()
            ).hexdigest(),
            "next_repeat": summary["next_repeat"],
        }
    study_plan = read(study_protocol)
    check_models(source_root, Path(launch["output_root"]), SOLVER_MODEL)
    check_base_order(study_plan, task_ids)
    output.mkdir()
    # The controller runs as root; the host launcher reads this folder on a relaunch.
    # The launch root above it is the launching user's and 0o700.
    output.chmod(0o755)
    run_id = uuid.uuid4().hex
    protocol = {
        "study": "corrections",
        "run_id": run_id,
        "org": f"corr-{run_id[:8]}",
        "repository": evaluation,
        "launch_output": launch["output_root"],
        "output_root": str(output),
        "study_protocol": {
            "path": str(study_protocol),
            "sha256": hashlib.sha256(study_protocol.read_bytes()).hexdigest(),
        },
        "loom_url": study_plan["loom_url"],
        "server_container": study_plan["server_container"],
        "sandbox_policy": study_plan["sandbox_policy"]["path"],
        "solver": read(Path(__file__).with_name("agent-plugin.json")),
        "solver_model": SOLVER_MODEL,
        "conventions": {
            "path": str(conventions_file),
            "sha256": hashlib.sha256(conventions_file.read_bytes()).hexdigest(),
        },
        "tasks": {t["task_id"]: {"base_commit": t["base_commit"]} for t in tasks},
        "schedule": plan_series(task_ids, evaluation, launch["repeats"], repeats_from=repeats_from),
        "repeats": launch["repeats"],
        "repeats_from": repeats_from,
        "max_spend_usd": launch["max_spend_usd"],
        "per_attempt_high_usd": PER_ATTEMPT_HIGH_USD,
        "corrections_min_effect": CORRECTIONS_MIN_EFFECT,
        "relaunch_of": relaunch_of,
        "qualified_from": earlier,
        "gold_added": gold_added(study_plan, task_ids),
    }
    images = {
        task_id: build_plugin_image(
            output,
            task_id,
            study_plan["harbor_images"][task_id]["agent"]["baseline"],
            source_root,
            build_owned_image,
        )
        for task_id in task_ids
    }
    protocol["plugin_images"] = images
    protocol["task_dirs"] = stage_tasks(study_plan, output, images, protocol)
    for task_id in task_ids:
        first = (
            (Path(protocol["task_dirs"][task_id]["no-loom"]) / "instruction.md")
            .read_text()
            .splitlines()[0]
        )
        if first.startswith("<"):
            raise Refused(
                f"prepare: task {task_id}: the conversation recorder drops a prompt "
                'that starts with "<"; '
                "reword its first line"
            )
        protocol["tasks"][task_id]["instruction_first_line"] = first
    protocol["capture_preflight"] = capture_preflight(
        controller_for(protocol), protocol, loader=loader
    )
    path = output / "protocol.json"
    write(path, protocol)
    return path


def leak_sources(study_plan: dict, task_dirs: dict) -> tuple[str, str]:
    """What the agent can read: `git log -p` of each task's checkout, and its files,
    issue and guidance."""
    root = Path(study_plan["output_root"])
    logs, texts = [], []
    for task_id, arms in task_dirs.items():
        workspace = root / "builds" / task_id / "agent/workspace"
        logs.append(
            subprocess.run(
                ["git", "-C", str(workspace), "log", "-p", "--no-color"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        texts.append((Path(arms["no-loom"]) / "instruction.md").read_text())
        for path in sorted(workspace.rglob("*")):
            if ".git" not in path.parts and path.is_file() and path.stat().st_size < 1_000_000:
                texts.append(path.read_text(errors="ignore"))
    return "\n".join(logs), "\n".join(texts)


def oracle_task(protocol: dict, task_id: str, index: int, conventions) -> str:
    """The No Loom task with the active conventions appended to its instruction."""
    source = Path(protocol["task_dirs"][task_id]["no-loom"])
    target = Path(protocol["output_root"]) / "tasks" / task_id / "oracle"
    if not target.exists():
        shutil.copytree(source, target)
        rules = "".join(f"\n- {c.text}" for c in active(conventions, index))
        instruction = target / "instruction.md"
        instruction.write_text(
            instruction.read_text() + "\n\nFollow these project conventions:" + rules + "\n"
        )
    return str(target)


async def qualify(protocol_path: Path, *, meter, run_trial=None) -> Path:
    """No Loom × 5 and the oracle × 3 on each convention's first applicable task, then
    `conventions.qualify`; a relaunch takes the earlier launch's file after its checks."""
    protocol = read(protocol_path)
    output = Path(protocol["output_root"])
    target = output / QUALIFIED
    if protocol["qualified_from"]:
        earlier = Path(protocol["qualified_from"])
        earlier_protocol = read(earlier / "corrections/protocol.json")
        if earlier_protocol["conventions"]["sha256"] != protocol["conventions"]["sha256"]:
            raise Refused("relaunch: the conventions file changed since the earlier launch")
        if (
            read(earlier / "launch.json")["source_sha256"]
            != read(Path(protocol["launch_output"]) / "launch.json")["source_sha256"]
        ):
            raise Refused("relaunch: the checkout changed since the earlier launch")
        shutil.copyfile(earlier / "corrections" / QUALIFIED, target)
        if hashlib.sha256(target.read_bytes()).hexdigest() != qualified_sha256(earlier):
            raise Refused(f"relaunch: {earlier}/corrections/{QUALIFIED} changed since prepare")
        write_qualified_conventions(protocol)
        return target
    conventions = load_conventions(Path(protocol["conventions"]["path"]))
    order = list(protocol["tasks"])
    gold = {order.index(t) + 1: added for t, added in protocol["gold_added"].items()}
    journal = Journal(output / JOURNAL)
    attempts = {"no-loom": {}, "oracle": {}}
    run_trial = run_trial or harbor_trial
    for index, arm, count in qualification_plan(conventions, gold):
        task_id = order[index - 1]
        task_dir = (
            protocol["task_dirs"][task_id]["no-loom"]
            if arm == "no-loom"
            else oracle_task(protocol, task_id, index, conventions)
        )
        for attempt in range(1, count + 1):
            slot = {
                "kind": "qualification",
                "arm": "no-loom",
                "mode": "baseline",
                "task_id": task_id,
                "session_index": index,
                "plugin": False,
                "order": None,
                "repeat": None,
            }
            check_meter(protocol, meter, journal, slot, attempt)
            result = await run_trial(
                protocol, slot, attempt, task_dir=task_dir, correction_rounds=0
            )
            check_blocked(meter, journal, slot, attempt, result=result)
            receipt_path = Path(result["trial"]) / "agent" / RECEIPT
            final = (read(receipt_path).get("final") or {}) if receipt_path.is_file() else {}
            journal.append(
                "completed" if not result["failure_kind"] else "infra_failed",
                {**slot, "arm": arm},
                attempt,
                generation_cost_usd=result["generation_cost_usd"],
                failure_kind=result["failure_kind"],
            )
            if not result["failure_kind"]:
                attempts[arm].setdefault(index, []).append(added_lines(final.get("diff", "")))
    study_plan = read(Path(protocol["study_protocol"]["path"]))
    log_text, repo_text = leak_sources(study_plan, protocol["task_dirs"])
    _, record = qualify_conventions(
        attempts["no-loom"],
        attempts["oracle"],
        conventions,
        gold,
        leaked=leaks(conventions, log_text, repo_text),
    )
    write(target, record)
    # Printed before the write that refuses when nothing qualified, so a refused launch
    # still shows why each convention dropped.
    for line in qualification_lines(record):
        print(line, flush=True)
    write_qualified_conventions(protocol)
    return target


def qualification_lines(record: dict) -> list[str]:
    """What the qualify phase prints: each dropped convention with its reason and the
    replacement pairs that survived, which the stale-rule row needs."""
    lines = [f"qualification: dropped {cid} ({why})" for cid, why in record["dropped"].items()]
    pairs = record["replacement_pairs_qualified"]
    lines.append(pairs_line("replacement pairs qualified", pairs))
    if not pairs:
        lines.append('stale-rule corrections will read "not measured"')
    return lines


# Command line


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="print the attempts and the spend of a launch")
    plan.add_argument("--eval", default="flask")
    plan.add_argument("--repeats", type=int, default=SERIES_REPEATS)
    plan.add_argument("--repeats-from", type=int, default=0)
    plan.add_argument("--qualified-from")
    plan.add_argument("--max-spend-usd", required=True)
    plan.add_argument(
        "--dataset", help="the suite lock's pinned dataset file; prints each convention's tasks"
    )
    report = sub.add_parser("report", help="print the study's report over launch outputs")
    report.add_argument("outputs", nargs="+")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[3]
    try:
        if args.command == "plan":
            print("\n".join(plan_lines(root, args)))
        else:
            print(report_text(args.outputs), end="")
    except (Refused, ValueError, OSError) as error:
        print(
            str(error) if isinstance(error, Refused) else f"corrections {args.command}: {error}",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
