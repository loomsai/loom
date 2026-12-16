"""Raw sessions vs extracted memory: an agent answers each question from Loom.

A harness (`bench/longmemeval.py --answerer agent`) turns its dataset into
`DatasetItem`s and hands them over with an `Adapter` that judges answers. For every
item this module builds one namespace both ways (extracted memories through
`memory.set_from_messages`, the raw turns through `conversation.import`), lets a bounded
Claude tool loop (`bench/agent_loop.py`) answer each question once per arm and repeat,
judges the answers, charges the item's construction from `cost.summary`, and erases the
namespace before the next item starts.

An arm is the set of tools the agent gets (`bench/agent_arms.py`): `extracted` searches
memories, `raw_sessions` searches and reads the turns, `both` gets all three, and
`raw_sessions_aa` repeats `raw_sessions` on a sample to measure the noise band. `shipped`
is Claude Code's own Loom surface (the plugin's hooks and its MCP listing behind tool
search), and `shipped_listed` the same with `conversation.search` added to the listing,
on a sample (`--listing-ab`).

The run is pre-registered: `--dry` writes a plan (items, arms, prompts and tool hashes,
the gate, the spend estimate) and a paid run refuses to start from a plan that does not
match this checkout. Every dollar goes through a `SpendLedger` whose journal lets
`--resume` continue a killed run and count the work the kill cut short. Treatment proofs
(each arm used only its own tools, and they answered) come before any score, and the
report says which comparison the gate read.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import csv
import dataclasses
import hashlib
import json
import logging
import math
import os
import random
import shlex
import shutil
import statistics
import subprocess
import sys
import time
import uuid
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx

from bench._gate import (
    DEFAULT_BAND_PP,
    DEFAULT_FAILURE_LIMIT,
    FEW_CLUSTERS,
    GateResult,
    JudgeCalibration,
    WithheldResult,
    _small_sample_line,
    band_from_null,
    flip_rate,
    majority_label,
    mean_labels,
    paired_gate,
    paired_score_gate,
)
from bench._http import apost
from bench.agent_arms import (
    EVENT_TIMEOUT_S,
    ISOLATED_OPS,
    PLUGIN_ROOT,
    SHIPPED_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    HookEnv,
    HookOutput,
    HttpDispatcher,
    Listing,
    McpDispatcher,
    McpError,
    McpSession,
    ShippedDispatcher,
    _loc_fields,
    arm_tools,
    canonical_json,
    chunk_sessions_in,
    claude_code,
    context_message,
    fetch_listing,
    fixture_sha256,
    forced_args,
    fresh_home,
    hit_kinds,
    hook_commands,
    key_kind,
    listing_diff,
    memory_keys_in,
    refs_in,
    render_listing_offline,
    run_event,
    tool_ops,
    tools_sha256,
)
from bench.agent_loop import (
    CALIBRATION_HIGH_USD,
    CALIBRATION_KEY,
    MIN_CACHE_PREFIX,
    TOOL_SEARCH,
    JournalReplay,
    LoopLimits,
    LoopResult,
    SpendCap,
    SpendLedger,
    extraction_cost_usd,
    model_family,
    modelled_cost_usd,
    observed_cost_usd,
    replay_journal,
    run_loop,
    spend_cap,
)
from bench.bench_namespaces import (
    ErasureScope,
    erase_bench_namespaces,
    erase_on_exit,
    erasure_bodies,
    forget_bench_namespace,
    register_bench_namespace,
    remember_bench_namespace,
)
from bench.bootstrap import (
    cluster_means,
    paired_bootstrap,
    two_sample_cluster_bootstrap,
    welch_df,
    welch_t_interval,
)
from bench.judges import ANTHROPIC_URL
from bench.models_used import fix_lines, policy_refusal, policy_violations, snapshot
from server.observability.cost_accumulator import embed_cost_usd, is_priced, turn_cost_usd
from server.operations.registry import OPERATIONS_BY_NAME

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 1

ARMS = ("extracted", "raw_sessions", "both", "shipped")  # the arms --agent-arms may name
AA_ARM = "raw_sessions_aa"
LISTED_ARM = "shipped_listed"  # shipped with LISTED_OP added to its listing (--listing-ab)
SHIPPED_ARMS = ("shipped", LISTED_ARM)
LISTED_OP = "conversation.search"
LISTING_ITEMS = 100  # the listing comparison's sample
TURN_REACHED_SHARE = 0.95  # a shipped arm's proof: items where a turn reached the model
HOOK_PROCESSES = 8  # hook events running at once (each starts node processes)
# Tools that can return a turn: a first Loom call to any other tool, on a question whose
# gold is a turn, counts toward the wrong-tool rate.
TURN_TOOLS = ("loom_search", "loom_conversation_search")
GATE_A, GATE_B = "extracted", "raw_sessions"  # the gate reads B − A
SAMPLE_ITEMS = 100  # the A/A sample
DEFAULT_MARGIN_PP = -3.0
DEFAULT_REPEATS = 3
DEFAULT_LATENCY_TAIL = 50
STAGES = ("pilot", "lme")

# Construction ops whose cost is the raw build (turn embeddings).
RAW_BUILD_OPS = frozenset(
    {"conversation.create", "conversation.import", "conversation.set_logging"}
)
# The search ops a loop's first search is read from; search.query serves `loom_search`.
SEARCH_OPS = ("memory.search", "conversation.search", "search.query")
MATCH_ORDER = ("lexical", "semantic", "both")  # conversation.search's `match` per hit
EMBEDDED_EXCERPT_CHARS = 2048  # a turn's prefix that gets a vector; the lexical leg reads all
TOOL_ERROR_LIMIT = 0.02  # an arm with more of its Loom calls erroring is withheld
CONVERSATION_PROOF_SHARE = 0.95

# Planning figures (a dry run prints them; the paid run measures).
LOOP_USD = (0.055, 0.14)  # one isolated loop, low and high
SHIPPED_LOOP_USD = (0.07, 0.26)  # one shipped loop: the hook context and loaded tools
JUDGE_USD = (0.002, 0.004)  # one judge call
CHARS_PER_TOKEN = 3  # characters of dataset text per token
# Extraction, priced per write body (one session or turn group). Every model call an
# extraction makes reads the extraction prompt besides the body's text, so its input has
# a part per body and a part per character; its output grows with the text.
EXTRACTION_PROMPT_TOKENS = 26_600  # input tokens per body besides its text
EXTRACTION_IN_PER_CHAR = 2.0  # input tokens per character of the body's turns
EXTRACTION_OUT_PER_CHAR = (0.44, 0.72)  # output tokens per character, low and high
EXTRACTION_CACHED_SHARE = (0.88, 0.70)  # input read from the prompt cache, low and high
FULL_CONTEXT_OUT_TOKENS = 2048
EXTRACTION_S = 12.5  # one set_from_messages call
# Extractions the server runs at once at the default concurrency: the reader runs'
# rate (about 24,000 calls in 5.4 h).
EXTRACTIONS_IN_FLIGHT = 16
LOOP_S = 27.0  # one loop: about 4.5 model requests
PRICE_ONLY_MODEL = "claude-haiku-5-5"

CHARGE_POLL_S, CHARGE_TIMEOUT_S = 5.0, 120.0
GUARD_POLL_S, GUARD_TIMEOUT_S = 5.0, 60.0
# Seconds the harness waits for one Loom call. An extraction makes more than one model
# call on the server, each allowed the server's LLM timeout (llm_request_timeout_s), and
# a call the harness gives up on is still paid for and still writes.
LOOM_CALL_TIMEOUT_S = 600.0
# The share of the server's ClickHouse connection pool the ingest may fill. Extractions
# and turn imports hold connections while they write; the agent loops' searches and the
# server's own workers need the rest.
INGEST_POOL_SHARE = 0.5
# The erasure the harness sends: one per namespace, which admin on that namespace (the
# measurement token's role) may request; a list scope needs an org-wide admin.
ERASURE_SCOPE: ErasureScope = "namespace"

INTERNAL_LINE = "This run is an internal decision tool; its numbers do not go to results.md."
PRODUCT_BODY_LINE = (
    "extracted runs on the product-default extraction body; it is not comparable with the "
    "published {title} reader numbers."
)
MINT_HINT = (
    "mint it with: loom mint-token --subject bench-raw-vs-extracted --org {org} "
    "--namespaces 'bench-raw-vs-extracted-home,*' --roles admin "
    "--consumer eval-raw-vs-extracted --traffic-class bench --ttl-days 7"
)
# A shipped loop's token (`ItemToken`): the role a plugin user holds on their own
# namespace, and a lifetime that ends the token of a killed run within a day (each token
# is revoked once its item's loops end).
ITEM_TOKEN_ROLE = "writer"
ITEM_TOKEN_TTL_DAYS = 1
DIRECT_COMMAND = "PYTHONPATH=$PWD .venv/bin/python bench/{harness}.py --answerer agent"
MAKE_TARGET = "make bench-raw-vs-extracted"
DECIDE_COMMAND = "PYTHONPATH=$PWD .venv/bin/python -m bench.raw_sessions decide"
RUN_AGAIN_DOC = 'see "Running a stage again" in docs/benchmarks/running.md'
# The make target's layout under its OUT: `plan-<folder>.json` and `<folder>/` per run,
# and the stage each folder belongs to (BEAM's two runs are one stage).
MAKE_FOLDERS = {"pilot": "pilot", "lme": "lme", "beam-500k": "beam", "beam-100k": "beam"}


# ---------------------------------------------------------------- types


@dataclass(frozen=True)
class Turn:
    role: str  # user | assistant
    content: str
    ts: datetime  # timezone-aware UTC
    dataset_ref: str  # LongMemEval "<session_id>:<k>"


@dataclass(frozen=True)
class Thread:
    thread_id: str  # the extraction body's session_id
    title: str  # fixed, so no titler call runs
    turns: tuple[Turn, ...]


@dataclass(frozen=True)
class Question:
    qid: str
    text: str
    date: str  # shown to the model in the first user turn, as the dataset writes it
    date_iso: str  # YYYY-MM-DD or "": memory.search's observation_date
    qtype: str
    gold_sessions: frozenset[str]
    gold_refs: frozenset[str]  # dataset refs of the turns that hold the answer
    abstention: bool
    payload: dict[str, Any]  # what the judge needs (the gold answer)
    judge_calls: int = 1  # judge requests per answer (BEAM: one per rubric item)


@dataclass(frozen=True)
class DatasetItem:
    item_id: str
    cluster: str
    write_bodies: tuple[dict[str, Any], ...]  # set_from_messages bodies, namespace blank
    threads: tuple[Thread, ...]
    questions: tuple[Question, ...]

    @property
    def chars(self) -> int:
        return sum(len(t.content) for th in self.threads for t in th.turns)


@dataclass
class JudgeOut:
    label: str | None  # CORRECT | WRONG | None
    score: float | None
    error: str
    usage: dict[str, int]  # prompt_tokens, completion_tokens


class Adapter(Protocol):
    harness: str  # the harness file's name: "longmemeval"
    title: str  # "LongMemEval-S"
    scale: str  # the dataset's scale ("500K" for BEAM), "" for a harness with one
    prefix: str  # item namespace prefix
    writer_agent: str
    # Extract an item's sessions one at a time, in order (BEAM: a later turn group revises
    # what an earlier one wrote). Such items start longest first.
    ingest_sequential: bool
    # "majority": one question per item, judged CORRECT or WRONG (LongMemEval).
    # "score": many questions per item, each scored 0–1 (BEAM's rubric).
    gate_kind: str
    margin_pp: float | None  # the gate's default margin; None = descriptive only
    expectations: Mapping[str, str]
    command_args: str  # run-time flags every printed command carries ("--dataset <path>")

    def extraction_body_sha256(self) -> str: ...

    async def judge(
        self, client: httpx.AsyncClient, q: Question, answer: str, model: str
    ) -> JudgeOut: ...

    async def calibrate(
        self, client: httpx.AsyncClient, model: str, item_ids: Sequence[str]
    ) -> tuple[dict[str, Any] | None, float]:
        """The judge calibration summary ({tpr, fpr, n_pos, n_neg, judge_model}, or None
        when nothing was judged) and what it cost."""
        ...

    async def full_context_row(
        self, client: httpx.AsyncClient, item_id: str, model: str, sem: asyncio.Semaphore
    ) -> tuple[dict[str, Any], float]:
        """One full-context reference row and what it cost."""
        ...


class StageStop(Exception):
    """Stops the stage with these lines and exit code."""

    def __init__(self, code: int, lines: Sequence[str]) -> None:
        super().__init__("; ".join(lines))
        self.code = code
        self.lines = list(lines)


# ---------------------------------------------------------------- small helpers


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def canonical_bytes(obj: Any) -> bytes:
    return canonical_json(obj).encode()


def plan_sha256(plan: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(plan)).hexdigest()


def seeded_order(ids: Iterable[str], seed: int) -> list[str]:
    """Item ids in a seeded order that does not depend on the dataset's order."""
    return sorted(ids, key=lambda i: sha256_text(f"{seed}:{i}"))


def usd(amount: float) -> str:
    """$1,500 / $2.50 / $0.071."""
    if abs(amount) < 1 and amount:
        return f"${amount:,.3f}"
    return f"${amount:,.2f}".removesuffix(".00")


def pct(share: float | None, digits: int = 1) -> str:
    return "—" if share is None else f"{100 * share:.{digits}f}%"


def pp(value: float) -> str:
    return f"{value:+.1f}".replace("-", "−")


def mean(values: Iterable[float]) -> float | None:
    vals = list(values)
    return sum(vals) / len(vals) if vals else None


def share(flags: Iterable[bool | None]) -> float | None:
    vals = [bool(f) for f in flags if f is not None]
    return sum(vals) / len(vals) if vals else None


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile, q in 0–100."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)]


def git_commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return ""
    return out.stdout.strip()


def free_suffix(path: Path, *others: Path) -> int:
    """The first k ≥ 1 for which `<path>.<k>` (and each `<other>.<k>`) names nothing."""
    k = 1
    while any(Path(f"{p}.{k}").exists() for p in (path, *others)):
        k += 1
    return k


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """The file's complete lines. A last line with no newline is one a kill cut in the
    middle of its append, and is left out."""
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text = text.rpartition("\n")[0]
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def append_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, sort_keys=True, default=str) + "\n")
        f.flush()
        os.fsync(f.fileno())


def rewrite_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    """Replace the file with `rows`, through a renamed temporary file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    append_jsonl(tmp, rows)
    os.replace(tmp, path)


# ---------------------------------------------------------------- plan


def plan_arms(arms: Sequence[str], aa: bool, listing_ab: bool = False) -> list[str]:
    return [*arms, *([LISTED_ARM] if listing_ab else []), *([AA_ARM] if aa else [])]


def arms_of(plan: Mapping[str, Any]) -> list[str]:
    """The plan's arms in table order (the plan stores them as a map with sorted keys)."""
    return [a for a in (*ARMS, LISTED_ARM, AA_ARM) if a in plan["arms"]]


def item_arms(arms: Sequence[str], item_id: str, plan: Mapping[str, Any]) -> list[str]:
    """The arms one item runs: the A/A copy and the listed arm only on their samples."""
    samples = {AA_ARM: plan["aa_items"], LISTED_ARM: plan.get("listing_items") or []}
    return [a for a in arms if a not in samples or item_id in samples[a]]


def plugin_tree_sha256() -> str:
    """One hash over the plugin's files: the hooks the shipped arms run come from here."""
    digest = hashlib.sha256()
    for path in sorted(PLUGIN_ROOT.rglob("*")):
        if path.is_file() and "node_modules" not in path.parts:
            digest.update(str(path.relative_to(PLUGIN_ROOT)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def shipped_listings() -> dict[str, Listing]:
    """The shipped arms' listings, rendered offline from this checkout."""
    listing = render_listing_offline()
    return {"shipped": listing, LISTED_ARM: listing.with_tool(LISTED_OP)}


def shipped_plan_entry(listing: Listing) -> dict[str, Any]:
    offered = listing.offered()
    return {
        "tools": [t["name"] for t in offered],
        "listing_sha256": listing.sha256,
        "listing_tools": listing.tool_hashes,
        "deferred": len(listing.deferred_names()),
        "upfront": [t["name"] for t in offered if not t.get("defer_loading")],
        "hooks": [
            f"{event}: " + " ".join(a.replace(str(PLUGIN_ROOT), "<plugin>") for a in argv)
            for event in EVENT_TIMEOUT_S
            for argv, _ in hook_commands(event)
        ],
        "plugin_tree_sha256": plugin_tree_sha256(),
    }


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def plan_hashes(adapter: Adapter, arms: Sequence[str]) -> dict[str, Any]:
    """What a paid run recomputes from this checkout and compares with the plan."""
    limits = LoopLimits()
    tools = {arm: arm_tools(arm) for arm in arms if arm in ISOLATED_OPS}
    entries: dict[str, Any] = {
        arm: {"tools": [t["name"] for t in offered], "tools_sha256": tools_sha256(offered)}
        for arm, offered in tools.items()
    }
    shipped: dict[str, Any] = {}
    if set(arms) & set(SHIPPED_ARMS):
        listings = shipped_listings()
        entries.update({a: shipped_plan_entry(listings[a]) for a in arms if a in SHIPPED_ARMS})
        if LISTED_ARM in entries:
            added = listings[LISTED_ARM].tools[-1]
            entries[LISTED_ARM]["added"] = {
                "tool": added["name"],
                "reminder_chars": len(added["name"]) + 1,
                "definition_chars": len(canonical_json(added)),
            }
        shipped = {
            "shipped_system_prompt_sha256": sha256_text(SHIPPED_SYSTEM_PROMPT),
            "claude_code_fixture_sha256": fixture_sha256(),
        }
    return {
        **shipped,
        "system_prompt_sha256": sha256_text(SYSTEM_PROMPT),
        "extraction_body_sha256": adapter.extraction_body_sha256(),
        "decision_rules_sha256": decision_rules_sha256(),
        "forced_args": {
            "memory.search": forced_args("memory.search", "<Question.date_iso>"),
            "conversation.search": forced_args("conversation.search", ""),
        },
        "limits": _limits_dict(limits),
        "effort": limits.effort,
        "arms": entries,
    }


def extraction_estimate(item: DatasetItem, model: str) -> tuple[float, float]:
    """Low and high USD of the server's extraction of one item: the prompt every write
    body's model calls read plus the body's characters in, output per character out, with
    the low end's larger cached share and smaller output."""
    chars = item.chars
    tokens_in = len(item.write_bodies) * EXTRACTION_PROMPT_TOKENS
    tokens_in += int(chars * EXTRACTION_IN_PER_CHAR)
    out_low, out_high = EXTRACTION_OUT_PER_CHAR
    cached_low, cached_high = EXTRACTION_CACHED_SHARE
    low = extraction_cost_usd(model, tokens_in, int(chars * out_low), int(tokens_in * cached_low))
    high = extraction_cost_usd(
        model, tokens_in, int(chars * out_high), int(tokens_in * cached_high)
    )
    return low, high


def item_estimate(
    item: DatasetItem, model: str, arms: Sequence[str], repeats: int, embed_model: str
) -> tuple[float, float]:
    """Low and high USD for one item: its extraction, the embeddings of its text (each
    turn as a turn and again in the memories written from it), the loops at the planning
    range, the judge calls of every answer and of the re-judged gating answers."""
    low, high = extraction_estimate(item, model)
    text_tokens = item.chars // CHARS_PER_TOKEN
    embed = embed_cost_usd(embed_model, 2 * text_tokens) if embed_model else 0.0
    per_question = len(item.questions) * repeats
    loop_low = per_question * sum(
        (SHIPPED_LOOP_USD if a in SHIPPED_ARMS else LOOP_USD)[0] for a in arms
    )
    loop_high = per_question * sum(
        (SHIPPED_LOOP_USD if a in SHIPPED_ARMS else LOOP_USD)[1] for a in arms
    )
    # Every answer, then the re-judge of repeat 1 in the two gating arms.
    judges = sum(q.judge_calls for q in item.questions) * (repeats * len(arms) + 2)
    return (
        low + embed + loop_low + judges * JUDGE_USD[0],
        high + embed + loop_high + judges * JUDGE_USD[1],
    )


def full_context_estimate(item: DatasetItem, model: str) -> tuple[float, float]:
    low = turn_cost_usd(model, input_tokens=item.chars // 4, output_tokens=200)
    high = turn_cost_usd(
        model, input_tokens=item.chars // CHARS_PER_TOKEN, output_tokens=FULL_CONTEXT_OUT_TOKENS
    )
    return low + JUDGE_USD[0], high + JUDGE_USD[1]


def build_plan(
    adapter: Adapter, items: Sequence[DatasetItem], args: argparse.Namespace
) -> dict[str, Any]:
    """The pre-registered plan. `args` holds resolved values (`resolve_dry_args`)."""
    ids = seeded_order([it.item_id for it in items], args.seed)
    by_id = {it.item_id: it for it in items}
    listing_ab = bool(getattr(args, "listing_ab", False))
    arms = plan_arms(args.agent_arms, args.aa, listing_ab)
    samples = {
        "aa_items": ids[:SAMPLE_ITEMS] if args.aa else [],
        "listing_items": ids[:LISTING_ITEMS] if listing_ab else [],
    }
    aa_items = samples["aa_items"]
    embed_model = _embedding_model()
    item_high: dict[str, float] = {}
    lows = highs = 0.0
    for i in ids:
        runs = item_arms(arms, i, samples)
        low, high = item_estimate(by_id[i], args.model, runs, args.repeats, embed_model)
        item_high[i] = round(high, 4)
        lows += low
        highs += high
    fc_high: dict[str, float] = {}
    fc_low = fc_high_total = 0.0
    if args.full_context:
        for i in ids:
            low, high = full_context_estimate(by_id[i], args.model)
            fc_high[i] = round(high, 4)
            fc_low += low
            fc_high_total += high
    # A score gate takes no judge calibration (its correction is defined for labels).
    calibration_high = CALIBRATION_HIGH_USD if adapter.gate_kind == "majority" else 0.0
    total_high = highs + calibration_high + fc_high_total
    sizes = [len(by_id[i].write_bodies) for i in ids]
    if adapter.ingest_sequential:
        eta = sequential_eta_s(sizes, args.concurrency)
    else:
        loops = sum(
            len(by_id[i].questions) * len(item_arms(arms, i, samples)) * args.repeats for i in ids
        )
        extracting = min(EXTRACTIONS_IN_FLIGHT, args.concurrency * args.ingest_concurrency)
        eta = sum(sizes) * EXTRACTION_S / extracting + loops * LOOP_S / args.model_concurrency
    # At most half the items: the other half runs under ingest load, the comparison.
    tail = min(int(args.latency_tail), len(ids) // 2)
    return {
        "schema": SCHEMA,
        "harness": adapter.harness,
        "stage": args.stage,
        "scale": adapter.scale,
        "org": args.org,
        "git_commit": git_commit(),
        "model": args.model,
        **plan_hashes(adapter, arms),
        "full_context": bool(args.full_context),
        "gate": {
            "comparison": [GATE_B, GATE_A],
            "kind": adapter.gate_kind,
            "margin_pp": None if args.gate_min_delta is None else float(args.gate_min_delta),
            "repeats": int(args.repeats),
            # A score gate's items are clusters of questions: a verdict over fewer than
            # FEW_CLUSTERS of them stands only when the sign-flip test confirms it.
            "few_clusters": FEW_CLUSTERS if adapter.gate_kind == "score" else 0,
        },
        "descriptive": [
            pair
            for pair in (
                ["both", GATE_A],
                ["both", GATE_B],
                ["shipped", "both"],
                [LISTED_ARM, "shipped"],
                [AA_ARM, GATE_B],
            )
            if set(pair) <= set(arms)
        ],
        "latency_tail": int(args.latency_tail),
        "latency_tail_items": ids[-tail:] if tail else [],
        "items": ids,
        "questions": {i: [q.qid for q in by_id[i].questions] for i in ids},
        "aa_items": aa_items,
        "listing_items": samples["listing_items"],
        "seed": int(args.seed),
        "expectations": dict(adapter.expectations),
        "item_high_usd": item_high,
        "full_context_high_usd": fc_high,
        "estimate_usd": {
            "low": round(lows + fc_low, 2),
            "high": round(total_high, 2),
            "items_low": round(lows, 2),
            "items_high": round(highs, 2),
            "calibration_high": calibration_high,
            "full_context_low": round(fc_low, 2),
            "full_context_high": round(fc_high_total, 2),
        },
        "eta_s": round(eta),
        # Up to the cent from the figures the run reserves, so the default cap holds every
        # reservation (a plan with no calibration has no slack to absorb the rounding).
        "max_spend_usd": math.ceil(
            100 * (sum(item_high.values()) + calibration_high + sum(fc_high.values()))
        )
        / 100,
    }


def sequential_eta_s(sizes: Sequence[int], concurrency: int) -> float:
    """Wall time of items that extract their sessions one at a time, started longest
    first `concurrency` at a time: each round lasts as long as its first, longest item."""
    rounds = sorted(sizes, reverse=True)[:: max(1, concurrency)]
    return EXTRACTION_S * sum(rounds)


def schedule_line(stage: str, title: str, sizes: Sequence[int], concurrency: int) -> str:
    """BEAM's chats extract their turn groups in order: how many chats, the longest, and
    the wall time when they start longest first."""
    eta = sequential_eta_s(sizes, concurrency)
    return (
        f"stage {stage} ({title}): {plural(len(sizes), 'chat')}, longest "
        f"{max(sizes, default=0):,} groups, ETA {eta_text(eta)} at {concurrency} chats"
    )


def _limits_dict(limits: LoopLimits) -> dict[str, int]:
    """The loop's budgets as the plan holds them (`effort` is held beside them)."""
    return {
        "tool_calls": limits.tool_calls,
        "tool_search_calls": limits.tool_search_calls,
        "model_turns": limits.model_turns,
        "result_chars": limits.result_chars,
        "max_tokens": limits.max_tokens,
    }


def plan_limits(plan: Mapping[str, Any]) -> LoopLimits:
    """The loop limits a paid run follows: the plan's."""
    return LoopLimits(**plan["limits"], effort=str(plan["effort"]))


def _embedding_model() -> str:
    from server.settings import settings

    model = str(settings.embedding_model or "")
    return model if is_priced(model) else ""


def server_pool_size() -> int:
    """The server's ClickHouse connection pool, from the env file it was started with
    (LOOM_ENV_FILE; LOOM_CH_POOL_MAXSIZE there, else the setting's default)."""
    from server.settings import settings

    return int(settings.ch_pool_maxsize)


def ingest_calls_bound(pool_size: int) -> int:
    """Extraction and import calls the run keeps in flight across all its items."""
    return max(1, int(pool_size * INGEST_POOL_SHARE))


def ingest_bound_line(pool_size: int) -> str:
    return (
        f"ingest bound: at most {ingest_calls_bound(pool_size)} extraction and import calls "
        f"in flight across items; the server's ClickHouse pool holds {pool_size} "
        "(LOOM_CH_POOL_MAXSIZE)"
    )


def write_plan(plan: Mapping[str, Any], path: Path) -> Path:
    """Writes the plan and, beside it, its item ids one per line (`X.json` → `X.ids`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_bytes(plan))
    ids = path.with_suffix(".ids")
    ids.write_text("\n".join(plan["items"]) + "\n")
    return ids


# Flags a plan holds: the value each takes from the plan.
PLAN_FLAGS: dict[str, Callable[[Mapping[str, Any]], Any]] = {
    "--stage": lambda p: p["stage"],
    "--scale": lambda p: p["scale"],
    "--org": lambda p: p["org"],
    "--model": lambda p: p["model"],
    "--agent-arms": lambda p: [a for a in arms_of(p) if a not in (AA_ARM, LISTED_ARM)],
    "--repeats": lambda p: p["gate"]["repeats"],
    "--gate-min-delta": lambda p: p["gate"]["margin_pp"],
    "--aa": lambda p: AA_ARM in p["arms"],
    "--listing-ab": lambda p: LISTED_ARM in p["arms"],
    "--full-context": lambda p: p["full_context"],
    "--latency-tail": lambda p: p["latency_tail"],
}


def given_plan_flags(args: argparse.Namespace) -> dict[str, Any]:
    """The plan-holding flags the command line set (argparse default None = unset)."""
    values = {
        "--stage": args.stage,
        "--scale": getattr(args, "scale", None),
        "--org": args.org,
        "--model": args.model,
        "--agent-arms": args.agent_arms,
        "--repeats": args.repeats,
        "--gate-min-delta": args.gate_min_delta,
        "--aa": args.aa,
        "--listing-ab": getattr(args, "listing_ab", None),
        "--full-context": args.full_context,
        "--latency-tail": args.latency_tail,
    }
    return {k: v for k, v in values.items() if v is not None}


def check_plan(
    plan: Mapping[str, Any], given: Mapping[str, Any], current: Mapping[str, Any]
) -> list[str]:
    """Refusal lines: a given flag with another value than the plan's, and every hash
    this checkout computes differently (`current` = `plan_hashes`)."""
    lines = []
    for flag, value in given.items():
        planned = PLAN_FLAGS[flag](plan)
        if _flag_value(value) == _flag_value(planned):
            continue
        shown = _flag_text(value)
        if flag in ("--model", "--org"):
            var = flag.removeprefix("--").upper()  # the make target's MODEL and ORG
            lines.append(
                f"plan: {flag} {shown} differs from the plan ({_flag_text(planned)}); drop it "
                f"(make: leave {var} unset) to run the plan's value, or write new plans with it "
                f"(--dry {flag} {shown}; make: DRY=1 {var}={shown})"
            )
        else:
            lines.append(
                f"plan: {flag} {shown} differs from the plan ({_flag_text(planned)}); drop the "
                "flag, the plan sets it"
            )
    for name, value in current.items():
        if plan.get(name) != value:
            moved = _listing_moves(plan, name, value)
            lines.append(
                f"plan: {name} at this checkout differs from the plan's{moved}; the prompts, "
                "tools, loop limits, extraction body or decision rows changed since the plan was "
                "written; write the plan again with --dry at this checkout"
            )
    return lines


def _listing_moves(plan: Mapping[str, Any], name: str, current: Any) -> str:
    """For the arms, the tools of the shipped listing that moved at this checkout, so the
    operator can tell another env file (many tools) from one changed description."""
    if name != "arms":
        return ""
    planned = plan["arms"].get("shipped") or {}
    now = current.get("shipped") or {}
    if "listing_tools" not in planned or "listing_tools" not in now:
        return ""
    diff = listing_diff(planned["listing_tools"], now["listing_tools"])
    return f" (shipped listing: {diff})" if diff else ""


def _flag_value(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, list | tuple):
        return sorted(value)
    return value


def _flag_text(value: Any) -> str:
    if isinstance(value, list | tuple):
        return ",".join(value)
    if isinstance(value, bool):
        return "on" if value else "off"
    if value is None:  # a descriptive plan's margin
        return "none"
    return str(value)


def _command(adapter: Adapter, base_url: str, tail: str) -> str:
    """A printed paid command: the harness, its own run-time flags, the base URL. The
    model and the org come from the plan, so neither is named."""
    head = DIRECT_COMMAND.format(harness=adapter.harness)
    flags = f" {adapter.command_args}" if adapter.command_args else ""
    return f"{head}{flags} --base-url {shlex.quote(base_url)} {tail}"


def make_folder(plan: Mapping[str, Any]) -> str:
    """The folder the make target runs this plan's stage in: `pilot`, `lme`,
    `beam-500k` or `beam-100k`."""
    if plan["stage"] == "beam":
        return f"beam-{str(plan['scale']).lower()}"
    return str(plan["stage"])


def _make_command(plan: Mapping[str, Any], base_url: str, out_root: Path, resume: bool) -> str:
    """The make form of a paid or resume command. It writes out the run-time variables
    (OUT, LOOM_BASE_URL) and never the model or the org, which come from the plan."""
    again = " RESUME=1" if resume else ""
    return (
        f"{MAKE_TARGET} STAGE={plan['stage']}{again} OUT={shlex.quote(str(out_root))} "
        f"LOOM_BASE_URL={shlex.quote(base_url)}"
    )


def next_lines(
    adapter: Adapter, plan: Mapping[str, Any], base_url: str, plan_path: Path, out: Path
) -> list[str]:
    """A dry run's last lines: the paid command for this plan. A plan written where the
    make target writes it (`<OUT>/plan-<folder>.json`) gets the make form first, and the
    direct form runs into that layout's folder."""
    head = "next (paid; needs the owner's yes): "
    folder = make_folder(plan)
    if plan_path.name != f"plan-{folder}.json":
        return [head + next_command(adapter, base_url, plan_path, out)]
    root = plan_path.parent
    direct = next_command(adapter, base_url, plan_path, root / folder)
    if folder == "beam-100k":  # the make target counts the 500K run's spend against its cap
        direct += f" --spent-before {shlex.quote(str(root / 'beam-500k' / 'record.json'))}"
    return [head + _make_command(plan, base_url, root, resume=False), "  or: " + direct]


def next_command(adapter: Adapter, base_url: str, plan_path: Path, out: Path) -> str:
    return _command(
        adapter, base_url, f"--plan {shlex.quote(str(plan_path))} --out {shlex.quote(str(out))}"
    )


def resume_command(
    adapter: Adapter, plan: Mapping[str, Any], base_url: str, out: Path, cap: SpendCap
) -> str:
    """The make form when `out` is the make layout's folder for the plan's stage, else the
    direct form. The make form of a BEAM 500K run started under MAX_SPEND_USD carries that
    cap: the 100K run the resume starts counts against it too."""
    if out.name != make_folder(plan):
        return _command(adapter, base_url, f"--resume {shlex.quote(str(out))}")
    command = _make_command(plan, base_url, out.parent, resume=True)
    if out.name == "beam-500k" and cap.source == "max_spend_usd":
        command += f" MAX_SPEND_USD={str(cap.usd).removesuffix('.0')}"
    return command


def dry_lines(
    adapter: Adapter,
    plan: Mapping[str, Any],
    plan_path: Path,
    ids_path: Path,
    base_url: str,
    out: Path,
) -> list[str]:
    arms = arms_of(plan)
    shown = []
    for arm in arms:
        if arm in (AA_ARM, LISTED_ARM):
            continue
        if arm == "shipped":
            entry = plan["arms"][arm]
            shown.append(
                f"shipped [plugin listing: {TOOL_SEARCH} + {entry['deferred']} deferred, "
                "primer, prompt-recall hook]"
            )
            continue
        tools = plan["arms"][arm]["tools"]
        listed = "all three" if len(tools) == 3 else ", ".join(tools)
        shown.append(f"{arm} [{listed}]")
    est = plan["estimate_usd"]
    lines = [
        f"stage {plan['stage']} ({adapter.title}), org {plan['org']}",
        "arms: " + " | ".join(shown),
    ]
    if LISTED_ARM in arms:
        added = OPERATIONS_BY_NAME[LISTED_OP].mcp_tool_name
        lines.append(
            f"listing comparison: shipped vs {LISTED_ARM} (+ {added}), "
            f"{len(plan['listing_items'])} items × {plan['gate']['repeats']}"
        )
    if AA_ARM in arms:
        lines.append(f"A/A: {AA_ARM} (raw_sessions again) on {len(plan['aa_items'])} items")
    lines += [
        f"model: {plan['model']} for the agent, the judge and every server LLM role "
        "(embedder exempt)",
        f"items {len(plan['items'])}, repeats {plan['gate']['repeats']}; estimate "
        f"{usd(est['low'])}–{usd(est['high'])} (items {usd(est['items_low'])}–"
        f"{usd(est['items_high'])}"
        + (f", calibration up to {usd(est['calibration_high'])}" if est["calibration_high"] else "")
        + (
            f", full_context {usd(est['full_context_low'])}–{usd(est['full_context_high'])}"
            if plan["full_context"]
            else ""
        )
        + f"); ETA {eta_text(plan['eta_s'])}",
        ingest_bound_line(server_pool_size()),
        gate_plan_line(plan["gate"]),
        f"plan: {plan_path} sha256 {plan_sha256(plan)[:12]}…; ids in {ids_path.name}",
        INTERNAL_LINE,
        *next_lines(adapter, plan, base_url, plan_path, out),
    ]
    return lines


def gate_plan_line(gate: Mapping[str, Any]) -> str:
    """The pre-registered comparison as a dry run prints it."""
    if gate["margin_pp"] is None:
        line = f"descriptive: {GATE_B} − {GATE_A} (no margin, no verdict)"
    else:
        line = f"gate {GATE_B} − {GATE_A} ≥ {pp(gate['margin_pp'])} pp"
    if gate["kind"] == "score":
        line += (
            "; mean score per question, resampled by item; under "
            f"{gate['few_clusters']} items the sign-flip test confirms a verdict"
        )
    return line


def eta_text(seconds: float) -> str:
    if seconds >= 36 * 3600:
        return f"~{seconds / 86400:.1f} days"
    if seconds >= 3600:
        return f"~{seconds / 3600:.0f} h"
    return f"~{max(1, round(seconds / 60))} min"


# ---------------------------------------------------------------- token


def token_claims(token: str) -> dict[str, Any] | None:
    """The JWT payload, unverified (the server verifies), or None for a non-JWT."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        return None
    return claims if isinstance(claims, dict) else None


def home_namespace(claims: Mapping[str, Any]) -> str:
    """The namespace named before `*` in the token's claim, the bench subject's default."""
    names = claims.get("namespaces") or []
    if isinstance(names, str):
        names = names.split(",")
    home = ""
    for name in names:
        if name == "*":
            return home
        home = home or str(name)
    return ""


def token_claims_refusals(token: str, org: str) -> list[str]:
    """One line per claim the measurement token lacks; the last names the mint command."""
    hint = MINT_HINT.format(org=org)
    claims = token_claims(token)
    if claims is None:
        return [f"token: the bench token must carry consumer=eval-… (it is not a JWT); {hint}"]
    lines = []
    consumer = str(claims.get("consumer") or "")
    if not consumer.startswith("eval-"):
        lines.append(
            f"token: the bench token must carry consumer=eval-… (it has {consumer or 'none'})"
        )
    traffic = str(claims.get("traffic_class") or "")
    if traffic != "bench":
        lines.append(
            f"token: the bench token must carry traffic_class=bench (it has {traffic or 'none'})"
        )
    if claims.get("org") != org:
        lines.append(f"token: org claim {claims.get('org') or 'none'} is not --org {org}")
    if not home_namespace(claims):
        lines.append('token: the bench token must carry a namespace named before "*"')
    if lines:
        lines[-1] += f"; {hint}"
    return lines


def policy_lines(model: str) -> list[str]:
    """The model-policy refusals: the env file is needed, then every role off `model`."""
    refusal = policy_refusal(model)
    if refusal:
        return [refusal]
    return fix_lines(policy_violations(snapshot(), model), model, os.environ["LOOM_ENV_FILE"])


# ---------------------------------------------------------------- the run


@dataclass
class Extraction:
    """One item's extraction in flight: what the heartbeat names for a sequential ingest."""

    number: int  # the item's place in the order extractions started, from 1
    namespace: str
    sessions: int
    started: float  # time.monotonic()
    done: int = 0


@dataclass
class Progress:
    """Counters the ingest and loop code move; the heartbeat prints them."""

    items_total: int = 0
    items_done: int = 0
    ingesting: int = 0  # items whose ingest is in flight
    sessions_total: int = 0
    sessions_extracted: int = 0
    loops_total: int = 0
    loops_done: int = 0
    loops_inflight: int = 0
    import_times: deque[float] = field(default_factory=lambda: deque(maxlen=100_000))
    sequential: bool = False  # items extract their sessions in order (BEAM's chats)
    extractions_started: int = 0
    extracting: dict[str, Extraction] = field(default_factory=dict)  # namespace -> extraction

    def imports_per_s(self, now: float) -> float:
        while self.import_times and self.import_times[0] < now - 60:
            self.import_times.popleft()
        return len(self.import_times) / 60


@dataclass
class ItemState:
    """What one item's ingest learnt, for the decomposition of its rows."""

    key_to_sessions: dict[str, set[str]] = field(default_factory=dict)
    ref_to_dataset: dict[str, str] = field(default_factory=dict)  # "session:<t>#<n>" -> ref
    session_of: dict[str, str] = field(default_factory=dict)  # dataset ref -> thread id
    turn_chars: dict[str, int] = field(default_factory=dict)  # dataset ref -> characters
    not_stored: set[str] = field(default_factory=set)
    sensitive: set[str] = field(default_factory=set)  # stored but never searchable


@dataclass
class Run:
    adapter: Adapter
    plan: dict[str, Any]
    items: dict[str, DatasetItem]
    loom: httpx.AsyncClient
    anthropic: httpx.AsyncClient
    base_url: str
    token: str
    out: Path
    ledger: SpendLedger
    cap: SpendCap
    concurrency: int = 4
    ingest_concurrency: int = 8
    import_concurrency: int = 8
    keep_namespaces: bool = False
    transcripts: int = 0
    rejudge: bool = True
    failure_limit: float = DEFAULT_FAILURE_LIMIT
    limits: LoopLimits = field(default_factory=LoopLimits)
    model_sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(16))
    # Every item's extraction and import calls together, under the server's pool.
    ingest_calls: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(ingest_calls_bound(server_pool_size()))
    )
    progress: Progress = field(default_factory=Progress)
    started: datetime = field(default_factory=lambda: datetime.now(UTC))
    sent: defaultdict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    static_prefix: dict[str, int] = field(default_factory=dict)
    server_health: Any = None
    retention_days: Any = None
    tools: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Shipped arms: the live listing per arm (preflight), the Anthropic client that sends
    # Claude Code's beta header, and the bound on hook events running at once.
    listings: dict[str, Listing] = field(default_factory=dict)
    shipped_anthropic: httpx.AsyncClient | None = None
    hook_sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(HOOK_PROCESSES))
    spend_cap_stop: str = ""  # "", "calibration" or "items"
    withheld: list[str] = field(default_factory=list)
    cap_lowered_on_resume: bool = False
    guard: asyncio.Task[None] | None = None  # the observed-model guard every loop waits on
    probe_namespace: str = ""
    transcripts_written: Counter[str] = field(default_factory=Counter)
    other_ingest_done: asyncio.Event = field(default_factory=asyncio.Event)
    pending_ingest: set[str] = field(default_factory=set)  # non-tail items not yet ingested
    # Held by a tail item from its ingest to its last loop, so no other tail item's ingest
    # runs under those loops.
    tail_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def org(self) -> str:
        return str(self.plan["org"])

    @property
    def model(self) -> str:
        return str(self.plan["model"])

    @property
    def arms(self) -> list[str]:
        return arms_of(self.plan)

    @property
    def repeats(self) -> int:
        return int(self.plan["gate"]["repeats"])

    @property
    def shipped(self) -> list[str]:
        return [a for a in self.arms if a in SHIPPED_ARMS]

    @property
    def register_extra(self) -> dict[str, str] | None:
        """What a namespace's registration adds: a run with a shipped arm registers memory
        namespaces, since the server makes only a memory namespace a token's default and a
        shipped loop's token must default to its item's (`ItemToken`)."""
        return {"kind": "memory"} if self.shipped else None

    def arms_for(self, item_id: str) -> list[str]:
        return item_arms(self.arms, item_id, self.plan)

    def ingest_finished(self, item_id: str) -> None:
        self.pending_ingest.discard(item_id)
        if not self.pending_ingest:
            self.other_ingest_done.set()

    async def post(
        self, op: str, body: Mapping[str, Any], namespace: str = "", *, attempts: int = 3
    ) -> Any:
        """POST /v1/<op>, a 5xx sent again up to `attempts` requests in all. A call that
        reached the server counts toward `namespace`'s sent ops, which the item's charge
        waits to see in cost.summary; a read timeout reached it too, and its work goes on."""
        try:
            r = await apost(
                self.loom,
                f"{self.base_url}/v1/{op}",
                body,
                token=self.token,
                timeout_s=LOOM_CALL_TIMEOUT_S,
                attempts=attempts,
            )
        except (httpx.HTTPStatusError, httpx.ReadTimeout):
            if namespace:
                self.sent[namespace][op] += 1
            raise
        if namespace:
            self.sent[namespace][op] += 1
        return r.json()

    async def ingest_post(self, op: str, body: Mapping[str, Any], namespace: str) -> Any:
        """`post` for an import, holding one of the run's ingest slots (an extraction takes
        its slot itself, before its clock starts)."""
        async with self.ingest_calls:
            return await self.post(op, body, namespace)

    async def post_path(self, path: str, body: Any) -> Any:
        """bench_namespaces' POST helper: registration and erasure, never counted."""
        r = await apost(
            self.loom,
            self.base_url + path,
            body,
            token=self.token,
            timeout_s=LOOM_CALL_TIMEOUT_S,
            attempts=3,
        )
        return r.json()

    async def erase(self, namespaces: list[str]) -> int:
        """Erase `namespaces`, one erasure each; the number accepted (refusals are logged)."""
        return await erase_bench_namespaces(
            self.post_path, org=self.org, namespaces=namespaces, scope=ERASURE_SCOPE
        )


# ---------------------------------------------------------------- preflight and probe


async def preflight(run: Run) -> list[str]:
    """Every refusal, all printed together (exit 2). The pure checks run first; the probe
    writes only when they passed."""
    lines = token_claims_refusals(run.token, run.org)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        lines.append(
            "anthropic: ANTHROPIC_API_KEY is not set; the agent and the judge run on the "
            "Anthropic API"
        )
    if not is_priced(run.model):
        lines.append(
            f"price: {run.model} has no price in server/observability/cost_accumulator.py; "
            "pick a priced model"
        )
    else:
        lines += policy_lines(run.model)
    if lines:
        return lines
    try:
        health = await run.loom.get(f"{run.base_url}/v1/health", timeout=10.0)
    except httpx.HTTPError as e:
        return [
            f"server: {run.base_url}/v1/health failed ({type(e).__name__}); start the server "
            "or pass --base-url"
        ]
    if health.status_code != 200:
        return [
            f"server: {run.base_url}/v1/health answered {health.status_code}; start the "
            "server or pass --base-url"
        ]
    with contextlib.suppress(ValueError):
        run.server_health = health.json()
    lines = await probe(run)
    if not lines and run.shipped:
        lines = await shipped_preflight(run)
    if not lines:
        lines = await count_static_prefix(run)
    if not lines:
        lines = await erasure_check(run)
    return lines


async def erasure_check(run: Run) -> list[str]:
    """Erase the probe namespace as every item namespace will be erased, so a token that
    cannot erase what the run writes is refused before the first paid call. A run that
    keeps its namespaces erases nothing and keeps the probe too."""
    if run.keep_namespaces:
        return []
    ns = run.probe_namespace
    body = erasure_bodies(run.org, [ns], scope=ERASURE_SCOPE)[0]
    try:
        await run.post_path("/v1/erasure.request", body)
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        if status == 403:
            hint = MINT_HINT.format(org=run.org)
            return [
                f"erasure: erasure.request refused (403) for {ns}: the bench token needs admin "
                f"on the namespaces the run writes, to erase each one; {hint}"
            ]
        return [f"erasure: erasure.request failed ({status}) for {ns}: {e.response.text[:400]}"]
    except httpx.HTTPError as e:
        return [f"erasure: erasure.request failed for {ns} ({type(e).__name__}): {e}"]
    forget_bench_namespace(run.org, ns)
    return []


async def shipped_preflight(run: Run) -> list[str]:
    """The shipped arms' surface: node for the hooks, the live listing against the plan's,
    for the listed arm conversation.search callable over MCP, and an item's token with MCP
    instructions that do not ask the model for a namespace and searching its item's
    namespace (`item_token_probe`). Sets each shipped arm's listing and tools."""
    lines = []
    if not await _node_runs():
        lines.append(
            "hooks: node is not on PATH; the shipped arm runs the plugin's hooks with node"
        )
    session = McpSession(run.loom, run.base_url, run.token, name=run.adapter.writer_agent)
    try:
        lines += await _shipped_surface(run, session)
    except (httpx.HTTPError, McpError, ValueError) as e:
        return [*lines, f"surface: the plugin MCP listing failed: {type(e).__name__}: {e}"]
    finally:
        await session.close()
    return lines or await item_token_probe(run)


async def _shipped_surface(run: Run, session: McpSession) -> list[str]:
    """The live listing and instructions, read through one MCP session as Claude Code
    opens it, checked against the plan; the listed arm's added tool called once."""
    lines = []
    live = await fetch_listing(session)
    for arm in run.shipped:
        listing = live.with_tool(LISTED_OP) if arm == LISTED_ARM else live
        diff = listing_diff(run.plan["arms"][arm]["listing_tools"], listing.tool_hashes)
        if diff:
            lines.append(
                f"surface: tools/list differs from the plan: {diff}; re-run --dry against this "
                "server (same LOOM_ENV_FILE and commit)"
            )
        run.listings[arm] = listing
        run.tools[arm] = listing.offered()
    if LISTED_ARM in run.arms:
        tool = OPERATIONS_BY_NAME[LISTED_OP].mcp_tool_name
        args = {"query": "probe", "namespace": run.probe_namespace, "namespace_scope": "this"}
        try:
            refused = bool(
                (await session.rpc("tools/call", {"name": tool, "arguments": args})).get("isError")
            )
        except (httpx.HTTPError, McpError, ValueError):
            refused = True
        if refused:
            lines.append(
                f"surface: {LISTED_OP} is not callable over MCP; run a server that serves "
                f"{LISTED_OP} to MCP clients"
            )
    return lines


@dataclass(frozen=True)
class ItemToken:
    """A shipped loop's token: writer on the item's namespace alone, which is its default
    (see `McpDispatcher`)."""

    name: str  # its name in the bench token's token list, which revokes it
    token: str = ""  # "" when the mint failed
    error: str = ""  # why the mint failed


async def mint_item_token(run: Run, ns: str) -> ItemToken:
    """A shipped loop's token for the item namespace `ns`, refused when the server says it
    defaults elsewhere (the mint's `saves_to`). A `saves_to` of null, a default the server
    could not read just then, keeps the token: the token's claim is settled before it is
    saved, and the preflight's `item_token_probe` showed such a token searches its item."""
    name = f"{ns}-shipped"
    body = {
        "name": name,
        "namespaces": [ns],
        "role": ITEM_TOKEN_ROLE,
        "ttl_days": ITEM_TOKEN_TTL_DAYS,
    }
    try:
        reply = await run.post_path("/v1/me/service_accounts.create", body)
    except httpx.HTTPError as e:
        return ItemToken(name, error=f"the bench token could not mint a token for {ns}: {e}")
    minted = ItemToken(name, str(reply.get("token") or ""))
    default = reply.get("saves_to")
    if default is not None and default != ns:
        await revoke_item_token(run, minted)
        return ItemToken(
            name,
            error=f"a token minted for {ns} defaults to {default or 'no namespace'}, so "
            "loom_search would not search the item; the server makes only a memory "
            "namespace a token's default",
        )
    return minted


async def revoke_item_token(run: Run, token: ItemToken) -> None:
    """Revoke a minted item token. A failure is logged, never raised: the token expires
    within ITEM_TOKEN_TTL_DAYS anyway."""
    if not token.token:
        return
    try:
        await run.post_path("/v1/me/service_accounts.revoke", {"name": token.name})
    except httpx.HTTPError as e:  # bookkeeping, never the measurement
        log.warning("revoking the item token %s failed (it expires on its own): %s", token.name, e)


async def item_token_probe(run: Run) -> list[str]:
    """A shipped loop's token, tried on the probe namespace before any paid call: minted,
    its MCP instructions, which the model reads, must not say it has no default
    namespace, and `loom_search` sent over MCP as a shipped loop sends it must search the
    probe namespace (`namespaces_searched`)."""
    ns = run.probe_namespace
    token = await mint_item_token(run, ns)
    if not token.token:
        return [f"surface: {token.error}"]
    session = McpSession(run.loom, run.base_url, token.token, name=run.adapter.writer_agent)
    search = OPERATIONS_BY_NAME["search.query"].mcp_tool_name
    args = {"query": "probe", "namespace": ns, "namespace_scope": "this"}  # as a loop sends it
    try:
        instructions = await session.open()
        result = await session.rpc("tools/call", {"name": search, "arguments": args})
    except (httpx.HTTPError, McpError, ValueError) as e:
        return [f"surface: {search} over MCP failed with the item token: {type(e).__name__}: {e}"]
    finally:
        await session.close()
        await revoke_item_token(run, token)
    lines = []
    if "no default namespace" in instructions.lower():
        lines.append(
            f"surface: the server sees no default namespace for a token minted for {ns}, so "
            "its MCP instructions would list namespaces"
        )
    structured = result.get("structuredContent")
    if result.get("isError"):
        refused = _loc_fields(structured.get("errors") if isinstance(structured, dict) else None)
        said = " ".join(str(c.get("text") or "") for c in result.get("content") or [])
        return lines + [
            f"surface: {search} over MCP refused the field {', '.join(refused)} a shipped "
            "loop sends"
            if refused
            else f"surface: {search} over MCP failed with the item token: {said[:400]}"
        ]
    searched = ((structured or {}).get("memory") or {}).get("namespaces_searched") or []
    if ns not in searched:
        lines.append(
            f"surface: {search} over MCP with a token for {ns} searched "
            f"{', '.join(searched) or 'no namespace'}"
        )
    return lines


async def _probe_call(run: Run, op: str, body: Mapping[str, Any]) -> tuple[int, Any]:
    """(status, body) of a probe call; status 0 for a transport error."""
    try:
        return 200, await run.post(op, body)
    except httpx.HTTPStatusError as e:
        return e.response.status_code, e.response.text[:400]
    except httpx.HTTPError as e:
        return 0, f"{type(e).__name__}: {e}"


async def probe(run: Run) -> list[str]:
    """A throwaway namespace that tries every surface the stage relies on, before any
    item write. Each line names the server capability that is missing."""
    org = run.org
    ns = f"{run.adapter.harness}-probe-{uuid.uuid4().hex[:8]}"
    remember_bench_namespace(org, ns)  # before registering: erasure covers a partial one
    run.probe_namespace = ns  # erased by the last preflight step (`erasure_check`)
    if not await register_bench_namespace(
        run.post_path,
        org=org,
        namespace=ns,
        description="raw vs extracted probe",
        capture=False,
        extra=run.register_extra,
    ):
        return [
            f"probe: namespace.register failed for {ns}; the bench token needs admin on "
            f"{org} (mint it with --roles admin)"
        ]
    status, reply = await _probe_call(
        run, "conversation.set_logging", {"org": org, "namespace": ns, "enabled": True}
    )
    if status == 403:
        return [
            f"conversation.set_logging refused (403) for {ns}: the bench token needs admin "
            "on its org (mint it with --roles admin)"
        ]
    if status != 200:
        return [f"probe: conversation.set_logging failed ({status}): {reply}"]
    status, reply = await _probe_call(run, "namespace.get", {"org": org, "namespace": ns})
    if status == 200 and isinstance(reply, dict):
        run.retention_days = reply.get("effective_retention_conversations_days")
    oldest = min(t.ts for it in run.items.values() for th in it.threads for t in th.turns)
    writer = {"org": org, "namespace": ns, "agent": run.adapter.writer_agent}
    status, reply = await _probe_call(
        run, "conversation.create", {**writer, "thread_id": "probe", "title": "Probe"}
    )
    if status != 200:
        return [f"probe: conversation.create failed ({status}): {reply}"]
    lines = []
    for k, text in enumerate(("probe alpha turn", "probe beta turn")):
        body = {
            **writer,
            "thread_id": "probe",
            "msg_id": f"probe:{k:05d}",
            "role": "user",
            "content": text,
            "ts": (oldest + timedelta(seconds=k)).isoformat(),
            "source_class": "imported",
        }
        status, reply = await _probe_call(run, "conversation.import", body)
        if status != 200:
            return [f"probe: conversation.import failed ({status}): {reply}"]
        if reply.get("stored") is False and reply.get("reason") == "deleted":
            return [
                f"retention: imports dated {oldest.date().isoformat()} are dropped (effective "
                f"retention {run.retention_days} days); run on a server with "
                f"LOOM_RETENTION_CONVERSATIONS_DAYS=0 and no org retention for {org}"
            ]
        if "indexed" not in reply:
            return [
                "surface: conversation.import replies carry no indexed field; run a server "
                "whose conversation.import reports indexed"
            ]
    identity = {"org": org, "namespace": ns, "agent": "*", "user_id": "-"}
    status, search = await _probe_call(
        run,
        "conversation.search",
        {
            **identity,
            "query": "probe",
            "search_mode": "lexical",
            "phrase": "alpha turn",
            "namespace_scope": "this",
            "top_k": 5,
        },
    )
    if status != 200:
        return [f"probe: conversation.search failed ({status}): {search}"]
    ignored = [f for f in search.get("ignored_args") or [] if f in ("search_mode", "phrase")]
    for name in ignored:
        lines.append(
            f"surface: conversation.search ignores {name} (ignored_args: {name}); run a server "
            "whose conversation.search accepts search_mode=lexical and phrase"
        )
    refs = [str(h.get("ref") or "") for h in search.get("hits") or [] if isinstance(h, dict)]
    refs = [r for r in refs if refs_in(r) == {r}]
    if not refs:
        lines.append(
            "surface: conversation.search returns no ref on its hits; run a server whose "
            "conversation.search returns session:<id>#<turn> refs"
        )
        return lines
    alpha = refs[0]
    if not alpha.endswith("#1"):
        lines.append(
            f"surface: conversation.search refs are not 1-based (got #{alpha.rsplit('#', 1)[1]}); "
            "the ref numbering changed, so the bench's gold mapping would be wrong"
        )
    status, got = await _probe_call(
        run, "conversation.get", {**identity, "ref": alpha, "window": 1}
    )
    got = got if isinstance(got, dict) else {}
    turns = got.get("turns") or got.get("messages") or []
    ignored_get = got.get("ignored_args") or []
    if status != 200 or {"ref", "window"} & set(ignored_get) or len(turns) < 2:
        lines.append(
            "surface: conversation.get ignores ref or window; run a server whose "
            "conversation.get reads {ref, window}"
        )
    if any("memory.search" in ISOLATED_OPS.get(a, ()) for a in run.arms):
        dispatcher = HttpDispatcher(
            run.loom,
            run.base_url,
            run.token,
            org=org,
            namespace=ns,
            allowed=tool_ops("extracted"),
            observation_date=_first_date_iso(run),
        )
        outcome = await dispatcher.call("loom_memory_search", {"query": "probe"})
        code = str(outcome.trace.get("error_code") or "")
        if outcome.is_error and code.startswith("4"):
            lines.append(
                f"surface: memory.search refused the harness's forced arguments ({code}): "
                f"{outcome.trace.get('excerpt', '')}"
            )
    return lines


def _first_date_iso(run: Run) -> str:
    for item_id in run.plan["items"]:
        item = run.items.get(item_id)
        if item and item.questions:
            return item.questions[0].date_iso
    return ""


async def count_static_prefix(run: Run) -> list[str]:
    """Tools and system tokens per arm, from the free token-counting endpoint: the prefix
    a forced turn still reads from the cache."""
    lines = []
    for arm in run.arms:
        shipped = arm in SHIPPED_ARMS
        client = run.shipped_anthropic if shipped and run.shipped_anthropic else run.anthropic
        body = {
            "model": run.model,
            "system": SHIPPED_SYSTEM_PROMPT if shipped else SYSTEM_PROMPT,
            "tools": run.tools[arm],
            "messages": [{"role": "user", "content": "x"}],
        }
        try:
            r = await apost(client, f"{ANTHROPIC_URL}/count_tokens", body, attempts=3)
            run.static_prefix[arm] = int(r.json().get("input_tokens") or 0)
            if shipped:  # the shape a loaded tool gives: Claude Code's context, a reference
                await apost(
                    client,
                    f"{ANTHROPIC_URL}/count_tokens",
                    shipped_shape(run.model, run.listings[arm]),
                    attempts=3,
                )
        except httpx.HTTPStatusError as e:
            what = "shipped" if shipped else arm
            lines.append(
                f"surface: the API refused the {what} request shape "
                f"({e.response.status_code}): {e.response.text[:300]}"
            )
        except httpx.HTTPError as e:
            lines.append(f"count_tokens: {type(e).__name__}: {e}")
    return lines


async def _node_runs() -> bool:
    try:
        proc = await asyncio.create_subprocess_exec(
            "node",
            "--version",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return await asyncio.wait_for(proc.wait(), 30) == 0
    except (OSError, TimeoutError):
        return False


def shipped_shape(model: str, listing: Listing) -> dict[str, Any]:
    """A count_tokens body with what only a shipped request holds: Claude Code's context
    message, a deferred tool loaded through a `tool_reference` result and its note."""
    recorded = claude_code()
    tool = next(t for t in listing.tools if t.get("defer_loading"))
    use = {
        "type": "tool_use",
        "id": "toolu_shape",
        "name": TOOL_SEARCH,
        "input": {"query": f"select:{tool['name']}"},
    }
    result = {
        "type": "tool_result",
        "tool_use_id": "toolu_shape",
        "content": [{"type": "tool_reference", "tool_name": tool["name"]}],
    }
    return {
        "model": model,
        "system": SHIPPED_SYSTEM_PROMPT,
        "tools": [*listing.offered(), tool],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "x"}]},
            context_message(primer="x", listing=listing, recall="x"),
            {"role": "assistant", "content": [use]},
            {
                "role": "user",
                "content": [
                    result,
                    {"type": "text", "text": recorded["tool_search"]["loaded_note"]},
                ],
            },
        ],
    }


# ---------------------------------------------------------------- ingest


async def ingest(run: Run, item: DatasetItem, ns: str, state: ItemState) -> dict[str, Any]:
    """Build the item's namespace both ways and return the receipt (items.jsonl's `ingest`).
    `broken` names the first construction failure, or is ""."""
    org = run.org
    receipt: dict[str, Any] = {
        "sessions": len(item.write_bodies),
        "extraction_calls": 0,
        "written": 0,
        "segments": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cached_tokens_in": 0,
        "threads": len(item.threads),
        "turns_sent": 0,
        "turns_stored": 0,
        "reasons": Counter(),
        "not_indexed": Counter(),
        "thread_id_matches": True,
        "extraction_s": 0.0,
        "import_s": 0.0,
        "broken": "",
    }
    for th in item.threads:
        for k, turn in enumerate(th.turns):
            state.ref_to_dataset[f"session:{th.thread_id}#{k + 1}"] = turn.dataset_ref
            state.session_of[turn.dataset_ref] = th.thread_id
            state.turn_chars[turn.dataset_ref] = len(turn.content)
    sessions = {str(b.get("session_id") or "") for b in item.write_bodies}
    receipt["thread_id_matches"] = sessions == {th.thread_id for th in item.threads}
    if not await register_bench_namespace(
        run.post_path,
        org=org,
        namespace=ns,
        description=f"{run.adapter.title} agent item",
        capture=False,
        extra=run.register_extra,
    ):
        receipt["broken"] = "namespace_register"
        return receipt
    try:
        await run.post(
            "conversation.set_logging", {"org": org, "namespace": ns, "enabled": True}, ns
        )
    except httpx.HTTPError:
        receipt["broken"] = "set_logging"
        return receipt
    failed = await _extract(run, item, ns, state, receipt)
    unindexed = await _import_threads(run, item, ns, state, receipt)
    receipt["unindexed"] = unindexed
    if failed:
        receipt["broken"] = "extraction_failed"
    elif receipt["turns_stored"] < receipt["turns_sent"]:
        receipt["broken"] = "turns_not_stored"
    elif not receipt["thread_id_matches"]:
        receipt["broken"] = "thread_id_mismatch"
    return receipt


async def _extract(
    run: Run, item: DatasetItem, ns: str, state: ItemState, receipt: dict[str, Any]
) -> int:
    """The extraction writes, concurrently (or in order for a sequential harness).
    Returns how many failed. Each is sent once: the server pays for the model before a 5xx
    can come back, so sending it again would pay twice."""
    sem = asyncio.Semaphore(1 if run.adapter.ingest_sequential else run.ingest_concurrency)
    failed = 0
    p = run.progress
    p.extractions_started += 1
    extraction = Extraction(p.extractions_started, ns, len(item.write_bodies), time.monotonic())
    p.extracting[ns] = extraction

    async def write(body: dict[str, Any]) -> None:
        nonlocal failed
        # The clock starts once the run-wide ingest slot is held, so `extraction_s` is the
        # server's time and not the wait for a slot.
        async with sem, run.ingest_calls:
            start = time.perf_counter()
            try:
                reply = await run.post(
                    "memory.set_from_messages",
                    {**body, "org": run.org, "namespace": ns},
                    ns,
                    attempts=1,
                )
            except httpx.HTTPError:
                failed += 1
                return
            finally:
                receipt["extraction_s"] += time.perf_counter() - start
                p.sessions_extracted += 1
                extraction.done += 1
        receipt["extraction_calls"] += 1
        receipt["segments"] += int(reply.get("segments") or 1)
        receipt["tokens_in"] += int(reply.get("tokens_in") or 0)
        receipt["tokens_out"] += int(reply.get("tokens_out") or 0)
        receipt["cached_tokens_in"] += int(reply.get("cached_tokens_in") or 0)
        written = reply.get("written") or []
        receipt["written"] += len(written)
        sid = str(body.get("session_id") or "")
        for w in written:
            key = str(w.get("memory_key") or "")
            if key:
                state.key_to_sessions.setdefault(key, set()).add(sid)

    try:
        await asyncio.gather(*(write(b) for b in item.write_bodies))
    finally:
        del p.extracting[ns]
    return failed


async def _import_threads(
    run: Run, item: DatasetItem, ns: str, state: ItemState, receipt: dict[str, Any]
) -> list[dict[str, Any]]:
    """The raw turns: threads in parallel, the turns of one thread in order (one holder of
    the thread's lease). Returns the import bodies of turns stored without a vector."""
    org, writer = run.org, run.adapter.writer_agent
    sem = asyncio.Semaphore(run.import_concurrency)
    unindexed: list[dict[str, Any]] = []
    start = time.perf_counter()

    async def import_thread(thread: Thread) -> None:
        base = {"org": org, "namespace": ns, "agent": writer, "thread_id": thread.thread_id}
        async with sem:
            try:
                await run.ingest_post("conversation.create", {**base, "title": thread.title}, ns)
            except httpx.HTTPError:
                pass  # its imports fail or store below; the receipt counts them
            for k, turn in enumerate(thread.turns):
                body = {
                    **base,
                    "msg_id": f"{thread.thread_id}:{k:05d}",
                    "role": turn.role,
                    "content": turn.content,
                    "ts": turn.ts.isoformat(),
                    "source_class": "imported",
                }
                receipt["turns_sent"] += 1
                try:
                    reply = await run.ingest_post("conversation.import", body, ns)
                except httpx.HTTPError:
                    receipt["reasons"]["error"] += 1
                    state.not_stored.add(turn.dataset_ref)
                    continue
                run.progress.import_times.append(time.monotonic())
                reason = str(reply.get("reason") or "")
                stored = reply.get("stored", True) is not False or reason == "duplicate"
                receipt["reasons"][reason or ("stored" if stored else "error")] += 1
                if not stored:
                    state.not_stored.add(turn.dataset_ref)
                    continue
                receipt["turns_stored"] += 1
                if reply.get("indexed") is False:
                    why = str(reply.get("not_indexed") or "embed_failed")
                    if why == "embed_failed":
                        unindexed.append(body)
                    else:
                        receipt["not_indexed"][why] += 1
                        state.sensitive.add(turn.dataset_ref)

    await asyncio.gather(*(import_thread(t) for t in item.threads))
    receipt["import_s"] = time.perf_counter() - start
    return unindexed


async def settle(
    run: Run, ns: str, receipt: dict[str, Any], unindexed: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    """Re-send each turn the embedder failed on once; a turn still without a vector breaks
    the item. Then the store fingerprint the loops start from."""
    still = 0
    for body in unindexed:
        try:
            reply = await run.ingest_post("conversation.import", body, ns)
        except httpx.HTTPError:
            still += 1
            continue
        if (
            reply.get("indexed") is False
            and (reply.get("not_indexed") or "embed_failed") == "embed_failed"
        ):
            still += 1
    not_indexed = Counter(receipt["not_indexed"])
    not_indexed["embed_failed"] = still
    return {
        "turns_indexed": receipt["turns_stored"] - sum(not_indexed.values()),
        "not_indexed": dict(not_indexed),
        "reimported": len(unindexed),
        "fingerprint_before": await fingerprint(run, ns),
        "fingerprint_after": None,
        "store_changed": False,
        "broken": "turns_unindexed" if still else "",
    }


async def fingerprint(run: Run, ns: str) -> dict[str, Any]:
    """The memory count and namespace version: only memory can move under the loops.
    Every identity axis is `*`: an extracted memory carries its session's id, and an axis
    left out reads as `-`."""
    body = {
        "org": run.org,
        "namespace": ns,
        "agent": "*",
        "user_id": "*",
        "session_id": "*",
        "count_only": True,
    }
    try:
        reply = await run.post("memory.list", body, ns)
    except httpx.HTTPError as e:
        return {"error": type(e).__name__}
    return {"total": reply.get("total"), "namespace_version": reply.get("namespace_version")}


# ---------------------------------------------------------------- charging


async def cost_rows(run: Run, ns: str, group_by: list[str]) -> dict[str, Any]:
    today = datetime.now(UTC).date()
    body = {
        "org": run.org,
        "namespace": ns,
        "from_date": min(run.started.date(), today).isoformat(),
        "to_date": today.isoformat(),
        "group_by": group_by,
        "include_cache": True,
    }
    reply: dict[str, Any] = await run.post("cost.summary", body)
    return reply


async def charge(
    run: Run, ns: str, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
) -> dict[str, Any]:
    """The item's construction and query-side cost from cost.summary, polled until every
    op sent to the namespace shows at least its sent count and two reads agree."""
    sent = dict(run.sent[ns])
    waited, previous = 0.0, None
    rows: list[dict[str, Any]] = []
    complete = False
    while True:
        try:
            data = await cost_rows(run, ns, ["operation", "model"])
            rows = [r for r in data.get("rows") or [] if r.get("operation") != "cost.summary"]
        except httpx.HTTPError:
            rows = []
        ops: Counter[str] = Counter()
        for r in rows:
            ops[str(r.get("operation") or "")] += int(r.get("ops") or 0)
        totals = (sum(ops.values()), round(sum(float(r.get("cost_usd") or 0) for r in rows), 6))
        covered = all(ops[op] >= n for op, n in sent.items())
        if covered and totals == previous:
            complete = True
            break
        if waited >= CHARGE_TIMEOUT_S:
            break
        previous = totals
        await sleep(CHARGE_POLL_S)
        waited += CHARGE_POLL_S
    return {"rows": rows, "complete": complete, "sent": sent, **classify(rows)}


def classify(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Construction and query sides of cost.summary rows, data-driven: the raw build ops,
    then any read-only registry op on the query side, then everything else (extraction
    and the worker passes over new memories) as the extracted build."""
    raw = {"tokens": 0, "embed_tokens": 0, "cost_usd": 0.0}
    extracted = {"tokens": 0, "embed_tokens": 0, "cost_usd": 0.0}
    query: dict[str, dict[str, Any]] = {}
    on_reads: dict[str, list[str]] = {}
    for r in rows:
        op = str(r.get("operation") or "")
        registered = OPERATIONS_BY_NAME.get(op)
        if op in RAW_BUILD_OPS:
            side = raw
        elif registered is not None and registered.read_only:
            side = query.setdefault(op, {"tokens": 0, "embed_tokens": 0, "cost_usd": 0.0, "ops": 0})
            side["ops"] += int(r.get("ops") or 0)
            model = str(r.get("model") or "")
            if model and int(r.get("tokens") or 0):  # an LLM on a read, not the embedder
                on_reads.setdefault(op, [])
                if model not in on_reads[op]:
                    on_reads[op].append(model)
        else:
            side = extracted
        side["tokens"] += int(r.get("tokens") or 0)
        side["embed_tokens"] += int(r.get("embed_tokens") or 0)
        side["cost_usd"] += float(r.get("cost_usd") or 0)
    total = raw["cost_usd"] + extracted["cost_usd"] + sum(q["cost_usd"] for q in query.values())
    return {
        "raw": raw,
        "extracted": extracted,
        "query": query,
        "server_models_on_reads": on_reads,
        "total_usd": round(total, 6),
    }


async def observed_model_guard(
    run: Run, ns: str, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
) -> None:
    """After the first item's ingest: the models the server actually ran. Another LLM
    than the plan's stops the run (exit 3): the env file read at preflight is not the one
    the server runs with. So does no LLM row at all: the guard could not check."""
    waited = 0.0
    while True:
        try:
            rows = (await cost_rows(run, ns, ["model", "operation"])).get("rows") or []
        except httpx.HTTPError:
            rows = []
        llm = [r for r in rows if r.get("model") and int(r.get("tokens") or 0)]
        for r in llm:
            if r["model"] != run.model:
                raise StageStop(
                    3,
                    [
                        f"withheld: model_policy: the server ran {r['model']} for "
                        f"{r.get('operation')} on the first item; set its role to {run.model} in "
                        "the server's env file and restart the server (the env file read at "
                        "preflight did not match the running server)"
                    ],
                )
        if llm:
            return
        if waited >= GUARD_TIMEOUT_S:
            raise StageStop(
                3,
                [
                    "withheld: model_policy: no server LLM call recorded for the first item "
                    f"within {GUARD_TIMEOUT_S:.0f} s; the guard could not check the extraction "
                    "model"
                ],
            )
        await sleep(GUARD_POLL_S)
        waited += GUARD_POLL_S


# ---------------------------------------------------------------- item run


async def run_item(run: Run, item: DatasetItem) -> dict[str, Any] | None:
    """One item: reserve, build, settle, loops, judges, charge, settle the ledger, write,
    erase. None when the cap refused it."""
    ns = f"{run.adapter.prefix}-{uuid.uuid4().hex[:10]}"
    high = float(run.plan["item_high_usd"][item.item_id])
    if run.spend_cap_stop or not run.ledger.reserve(item.item_id, high, ns):
        if not run.spend_cap_stop:
            run.spend_cap_stop = "items"
            run.withheld.append(run.cap.withheld_line(item.item_id, high, run.ledger.left))
        run.ingest_finished(item.item_id)
        return None
    started = time.perf_counter()
    remember_bench_namespace(run.org, ns)
    state = ItemState()
    if item.item_id in run.plan["latency_tail_items"]:
        # Its loops run with no ingest in flight: every other item has ingested, and the
        # lock keeps the next tail item's ingest behind this item's last loop.
        await run.other_ingest_done.wait()
        async with run.tail_lock:
            receipt, settled, broken, rows = await _build_and_answer(run, item, ns, state)
    else:
        receipt, settled, broken, rows = await _build_and_answer(run, item, ns, state)
    construction = await charge(run, ns)
    server_usd = construction["total_usd"]
    if not construction["complete"]:
        server_usd = max(
            server_usd,
            extraction_cost_usd(
                run.model, receipt["tokens_in"], receipt["tokens_out"], receipt["cached_tokens_in"]
            ),
        )
    actual = server_usd + sum(r["observed_usd"] + r["judge_usd"] for r in rows)
    run.ledger.settle(item.item_id, round(actual, 6))  # the settle line, then the rows
    # Erased before the item counts as done: a kill in between reruns the item, never
    # leaves its namespace behind. A refused erasure stays for the exit block.
    erased = False
    if not run.keep_namespaces:
        erased = bool(await run.erase([ns]))
        if erased:
            forget_bench_namespace(run.org, ns)
    record = {
        "item": item.item_id,
        "namespace": ns,
        "ingest": {
            **receipt,
            "reasons": dict(receipt["reasons"]),
            "not_indexed": dict(receipt["not_indexed"]),
        },
        "settle": settled,
        "broken": broken,
        "construction": construction,
        "server_models_on_reads": construction["server_models_on_reads"],
        "spend": {"reserved": high, "actual": round(actual, 6)},
        "erased": erased,
        "wall_s": round(time.perf_counter() - started, 3),
    }
    # The rows first: the items.jsonl line marks the item done, and a resume drops the
    # rows of an item that has none.
    append_jsonl(run.out / "rows.jsonl", rows)
    append_jsonl(run.out / "items.jsonl", [record])
    run.progress.items_done += 1
    print(_item_line(run, item, ns, receipt, settled, rows, broken, erased), flush=True)
    return record


async def _build_and_answer(
    run: Run, item: DatasetItem, ns: str, state: ItemState
) -> tuple[dict[str, Any], dict[str, Any], str, list[dict[str, Any]]]:
    """Ingest, settle, then (unless the item broke) the loops after the model guard's
    verdict: (receipt, settle record, broken reason, rows)."""
    run.progress.ingesting += 1
    try:
        receipt = await ingest(run, item, ns, state)
    finally:
        run.progress.ingesting -= 1
        run.ingest_finished(item.item_id)
    unindexed = receipt.pop("unindexed", [])
    settled: dict[str, Any] = {}
    broken = str(receipt["broken"])
    if not broken:
        settled = await settle(run, ns, receipt, unindexed)
        broken = settled.pop("broken")
    rows: list[dict[str, Any]] = []
    if broken:
        return receipt, settled, broken, rows
    if run.guard is None:  # the first item to get here; no await since the check
        run.guard = asyncio.create_task(observed_model_guard(run, ns))
    # Shielded: one item's cancellation must not cancel the verdict the others wait on.
    await asyncio.shield(run.guard)
    rows = await _answer_item(run, item, ns, state)
    settled["fingerprint_after"] = await fingerprint(run, ns)
    settled["store_changed"] = settled["fingerprint_after"] != settled["fingerprint_before"]
    for row in rows:
        row["store_changed"] = settled["store_changed"]
    return receipt, settled, broken, rows


def _item_line(
    run: Run,
    item: DatasetItem,
    ns: str,
    receipt: Mapping[str, Any],
    settled: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    broken: str,
    erased: bool,
) -> str:
    p = run.progress
    planned = sum(len(run.arms_for(item.item_id)) * run.repeats for _ in item.questions)
    s = run.ledger.summary()
    state = f"broken: {broken}" if broken else f"loops {len(rows)}/{planned}"
    return (
        f"item {p.items_done}/{p.items_total} ns={ns[:12]}… ingest {receipt['sessions']} sessions "
        f"{receipt['turns_stored']}/{receipt['turns_sent']} turns, "
        f"{settled.get('turns_indexed', 0)} indexed | {state} | charged, "
        f"{'erased' if erased else 'kept'} | {usd(s['spent_usd'])} spent, "
        f"{usd(s['reserved_usd'])} reserved of {usd(s['cap_usd'])}"
    )


async def _answer_item(
    run: Run, item: DatasetItem, ns: str, state: ItemState
) -> list[dict[str, Any]]:
    """Every loop of the item, then the judges. An item with a shipped arm mints its token
    first and revokes it once the loops end."""
    arms = run.arms_for(item.item_id)
    token = await mint_item_token(run, ns) if any(a in SHIPPED_ARMS for a in arms) else None
    loops = [
        run_question(run, item, ns, state, q, arm, r, token)
        for q in item.questions
        for arm in arms
        for r in range(run.repeats)
    ]
    try:
        rows = await asyncio.gather(*loops)
    finally:
        if token is not None:
            await revoke_item_token(run, token)
    questions = {q.qid: q for q in item.questions}
    await asyncio.gather(*(_judge_row(run, questions[r["question"]], r) for r in rows))
    if run.rejudge:
        again = [r for r in rows if r["repeat"] == 0 and r["arm"] in (GATE_A, GATE_B)]
        await asyncio.gather(
            *(_judge_row(run, questions[r["question"]], r, rejudge=True) for r in again)
        )
    return list(rows)


async def _judge_row(run: Run, q: Question, row: dict[str, Any], *, rejudge: bool = False) -> None:
    """Judge the row's answer: its label and score, or with `rejudge` a second reading
    of them (`rejudge_label`, `rejudge_score`) for the judge flip rate."""
    if row["error"]:  # the loop failed: no answer to judge
        row["judge_error"] = row["error"]
        return
    async with run.model_sem:
        out = await run.adapter.judge(run.anthropic, q, row["answer"], run.model)
    cost = turn_cost_usd(
        run.model,
        input_tokens=int(out.usage.get("prompt_tokens") or 0),
        output_tokens=int(out.usage.get("completion_tokens") or 0),
    )
    row["judge_usd"] = round(row.get("judge_usd", 0.0) + cost, 6)
    if rejudge:
        row["rejudge_label"], row["rejudge_score"] = out.label, out.score
    else:
        row["label"], row["score"], row["judge_error"] = out.label, out.score, out.error


@dataclass
class ShippedStart:
    """What a shipped loop starts from: the hooks' outputs, the context message that
    carries them, and the dispatcher with its MCP session."""

    hooks: dict[str, HookOutput]
    context: dict[str, Any]
    dispatcher: ShippedDispatcher
    mcp: McpDispatcher


async def start_shipped(
    run: Run,
    home: Path,
    session: McpSession,
    ns: str,
    q: Question,
    arm: str,
    token: ItemToken,
) -> ShippedStart:
    """What Claude Code does before the model's first request: the SessionStart and
    UserPromptSubmit hooks run in `home`, then the MCP session opens. The hooks run on the
    item's `token`, as a plugin user's hooks share their MCP credential, so what they read
    across namespaces is the item's alone. Their memory reads go through `context.pack`,
    which searches with `auto_touch` off, so they credit nothing without an `eval-` claim."""
    env = HookEnv(
        home=home,
        base_url=run.base_url,
        token=token.token,
        org=run.org,
        namespace=ns,
        agent=run.adapter.writer_agent,
        session_id=str(uuid.uuid4()),
    )
    primer = await run_event(
        env, "SessionStart", {"hook_event_name": "SessionStart", "source": "startup"}, run.hook_sem
    )
    recall = await run_event(
        env,
        "UserPromptSubmit",
        {"hook_event_name": "UserPromptSubmit", "prompt": q.text},
        run.hook_sem,
    )
    instructions = await session.open()
    listing = Listing(run.listings[arm].tools, instructions)
    mcp = McpDispatcher(session, namespace=ns)
    return ShippedStart(
        hooks={"SessionStart": primer, "UserPromptSubmit": recall},
        context=context_message(primer=primer.text, listing=listing, recall=recall.text),
        dispatcher=ShippedDispatcher(mcp, listing),
        mcp=mcp,
    )


async def run_question(
    run: Run,
    item: DatasetItem,
    ns: str,
    state: ItemState,
    q: Question,
    arm: str,
    repeat: int,
    token: ItemToken | None = None,
) -> dict[str, Any]:
    """One loop of one arm on one question; a shipped arm's loop runs on the item's
    `token`."""
    first = [{"type": "text", "text": f"Current date: {q.date}\n\n{q.text}"}]
    shipped: ShippedStart | None = None
    run.progress.loops_inflight += 1
    start = time.perf_counter()
    try:
        if arm in SHIPPED_ARMS:
            result, shipped = await _shipped_loop(run, item, ns, q, arm, repeat, first, token)
        else:
            dispatcher = HttpDispatcher(
                run.loom,
                run.base_url,
                run.token,
                org=run.org,
                namespace=ns,
                allowed=tool_ops(arm),
                observation_date=q.date_iso,
                ingest_inflight=lambda: run.progress.ingesting,
            )
            result = await run_loop(
                run.anthropic,
                model=run.model,
                system=SYSTEM_PROMPT,
                tools=run.tools[arm],
                first_user=first,
                dispatcher=dispatcher,
                limits=run.limits,
                model_sem=run.model_sem,
            )
    finally:
        run.progress.loops_inflight -= 1
        run.progress.loops_done += 1
    wall = time.perf_counter() - start
    for c in result.calls:  # what reached the server, which the item's charge waits for
        refused = c.trace.get("write_refused") or c.trace.get("error_code") == "transport"
        if c.op and not refused:
            run.sent[ns][c.op] += 1
    row = make_row(run, item, state, q, arm, repeat, result, wall, shipped)
    if run.transcripts_written[arm] < run.transcripts:
        run.transcripts_written[arm] += 1
        folder = run.out / "transcripts" / arm
        folder.mkdir(parents=True, exist_ok=True)
        system = SHIPPED_SYSTEM_PROMPT if arm in SHIPPED_ARMS else SYSTEM_PROMPT
        (folder / f"{q.qid}-r{repeat}.json").write_text(
            json.dumps({"system": system, "messages": result.messages}, default=str)
        )
    return row


async def _shipped_loop(
    run: Run,
    item: DatasetItem,
    ns: str,
    q: Question,
    arm: str,
    repeat: int,
    first: list[dict[str, Any]],
    token: ItemToken | None,
) -> tuple[LoopResult, ShippedStart | None]:
    """One shipped loop on a fresh developer machine: a new, empty home for the hooks and
    a new MCP session on the item's token. Afterwards the session is ended and the home
    removed (kept with --keep-namespaces)."""
    if token is None or not token.token:
        why = token.error if token is not None else "no token was minted"
        return _failed_loop(f"shipped start failed: item token: {why}"), None
    name = "".join(c if c.isalnum() or c in "-_." else "_" for c in f"{item.item_id}-{q.qid}")
    home = fresh_home(run.out / "homes", f"{name}-{arm}-r{repeat}")
    session = McpSession(run.loom, run.base_url, token.token, name=run.adapter.writer_agent)
    try:
        try:
            shipped = await start_shipped(run, home, session, ns, q, arm, token)
        except (httpx.HTTPError, McpError, ValueError) as e:
            return _failed_loop(f"shipped start failed: {type(e).__name__}: {e}"), None
        result = await run_loop(
            run.shipped_anthropic or run.anthropic,
            model=run.model,
            system=SHIPPED_SYSTEM_PROMPT,
            tools=run.tools[arm],
            first_user=first,
            dispatcher=shipped.dispatcher,
            limits=run.limits,
            model_sem=run.model_sem,
            after_first=[shipped.context],
        )
        return result, shipped
    finally:
        await session.close()
        if not run.keep_namespaces:
            shutil.rmtree(home, ignore_errors=True)


def _failed_loop(error: str) -> LoopResult:
    """A loop that never asked the model: the row is an error, not a wrong answer."""
    return LoopResult(
        answer="",
        requests=[],
        calls=[],
        turns=0,
        limit_hit=False,
        tool_search_calls=0,
        messages=[],
        error=error,
    )


def hook_fields(hooks: Mapping[str, HookOutput]) -> dict[str, dict[str, Any]]:
    """Per hook event, its size and time, and the refs, keys and chunk ids its text holds."""
    return {
        event: {
            "chars": len(out.text),
            "ms": out.ms,
            "timed_out": out.timed_out,
            "previewed": out.previewed,
            "refs": sorted(refs_in(out.text)),
            "memory_keys": sorted(memory_keys_in(out.text)),
            "chunk_sessions": sorted(chunk_sessions_in(out.text)),
        }
        for event, out in hooks.items()
    }


def first_turn_called(messages: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the model's first turn asked for a tool (tool search included)."""
    first = next((m for m in messages if m["role"] == "assistant"), None)
    return first is not None and any(b.get("type") == "tool_use" for b in first["content"])


def make_row(
    run: Run,
    item: DatasetItem,
    state: ItemState,
    q: Question,
    arm: str,
    repeat: int,
    result: LoopResult,
    wall_s: float,
    shipped: ShippedStart | None = None,
) -> dict[str, Any]:
    requests = [
        {
            "in": r.input,
            "cache_read": r.cache_read,
            "cache_write_5m": r.cache_write_5m,
            "cache_write_1h": r.cache_write_1h,
            "out": r.output,
            "resent": r.resent,
            "forced": r.forced,
        }
        for r in result.requests
    ]
    errors = Counter(  # a write the shipped dispatcher refused is no Loom error
        str(c.trace.get("error_code") or ("unknown_tool" if not c.op else "error"))
        for c in result.calls
        if c.is_error and not c.trace.get("write_refused")
    )
    trace = [_trace_entry(c) for c in result.calls]
    hooks = hook_fields(shipped.hooks) if shipped else {}
    loom_calls = [c for c in result.calls if c.tool != TOOL_SEARCH]
    return {
        "item": item.item_id,
        "question": q.qid,
        "qtype": q.qtype,
        "abstention": q.abstention,
        "arm": arm,
        "repeat": repeat,
        "answer": result.answer,
        "error": result.error,
        "requests": requests,
        "in_tok": sum(r.total_input for r in result.requests),
        "cache_read": sum(r.cache_read for r in result.requests),
        "cache_write": sum(r.cache_write_5m + r.cache_write_1h for r in result.requests),
        "out_tok": sum(r.output for r in result.requests),
        "observed_usd": round(observed_cost_usd(run.model, result.requests), 6),
        "modelled_usd": round(
            modelled_cost_usd(
                run.model, result.requests, static_prefix=run.static_prefix.get(arm, 0)
            ),
            6,
        ),
        "calls": len(loom_calls),
        "calls_by_tool": dict(Counter(c.tool for c in result.calls)),
        "turns": result.turns,
        "limit_hit": result.limit_hit,
        "tool_search_calls": result.tool_search_calls,
        "writes_refused": shipped.mcp.writes_refused if shipped else 0,
        "hooks": hooks,
        "first_turn_loom_call": first_turn_called(result.messages) if shipped else None,
        "tool_errors": sum(errors.values()),
        "tool_error_codes": dict(errors),
        "trace": trace,
        **decompose(state, q, arm, trace, list(hooks.values())),
        "wall_s": round(wall_s, 3),
        "label": None,
        "score": None,
        "judge_error": "",
        "judge_usd": 0.0,
    }


def _trace_entry(c: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(c.text)
    except ValueError:
        parsed = None
    entry = {
        "tool": c.tool,
        "op": c.op,
        "args_sha256": c.args_sha256,
        "result_chars": c.result_chars,
        "truncated": c.truncated,
        "latency_ms": c.latency_ms,
        "ingest_inflight": int(c.trace.get("ingest_inflight") or 0),
        "is_error": c.is_error,
        "refs": sorted(refs_in(c.text)),
        "memory_keys": sorted(memory_keys_in(c.text)),
        "chunk_sessions": sorted(chunk_sessions_in(c.text)),
        "hit_kinds": dict(hit_kinds(c.op, parsed)),
        "matches": dict(c.matches),
    }
    kept = (
        "error_code",
        "excerpt",
        "forced_field_refused",
        "refused_fields",
        "search_mode",
        "write_refused",
        "namespace_overridden",
        "tool_search",
        "found",
    )
    for key in kept:
        if key in c.trace:
            entry[key] = c.trace[key]
    return entry


# ---------------------------------------------------------------- decomposition


def _gold_hit(state: ItemState, q: Question, entry: Mapping[str, Any]) -> set[str]:
    """The kinds of evidence in one call's result that point at the question's gold:
    `turn` (a ref), `chunk`, `summary` or `fact` (a memory key)."""
    kinds = set()
    for ref in entry["refs"]:
        dataset_ref = state.ref_to_dataset.get(ref)
        if dataset_ref and (
            dataset_ref in q.gold_refs or state.session_of.get(dataset_ref) in q.gold_sessions
        ):
            kinds.add("turn")
    if set(entry["chunk_sessions"]) & q.gold_sessions:
        kinds.add("chunk")
    for key in entry["memory_keys"]:
        kind = key_kind(key)
        if kind == "fact":
            sessions = state.key_to_sessions.get(key, set())
        elif kind == "summary":
            sessions = {key.removeprefix("summary:")}
        else:
            sessions = set(chunk_sessions_in(key))
        if sessions & q.gold_sessions:
            kinds.add(kind)
    return kinds


def decompose(
    state: ItemState,
    q: Question,
    arm: str,
    trace: Sequence[Mapping[str, Any]],
    hooks: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Where the gold was lost: at construction, in retrieval, or after it reached the
    model. None where the question has no gold. A shipped arm's hook texts count as
    reaching the model, as its tool results do."""
    has_gold = bool(q.gold_sessions or q.gold_refs)
    kinds_by_call = [_gold_hit(state, q, e) for e in trace]
    hook_kinds = [_gold_hit(state, q, h) for h in hooks]
    reached = set().union(*kinds_by_call, *hook_kinds)
    first = next((i for i, e in enumerate(trace) if e["op"] in SEARCH_OPS), None)
    first_gold = bool(kinds_by_call[first]) if first is not None else False
    first_match = ""
    if first is not None and trace[first]["op"] == "conversation.search":
        for ref, match in trace[first]["matches"].items():
            dataset_ref = state.ref_to_dataset.get(ref)
            if dataset_ref and (
                dataset_ref in q.gold_refs or state.session_of.get(dataset_ref) in q.gold_sessions
            ):
                first_match = match
                break
    ext_survived = any(s & q.gold_sessions for s in state.key_to_sessions.values())
    raw_survived = all(r not in state.not_stored and r not in state.sensitive for r in q.gold_refs)
    either = ext_survived or raw_survived
    survived = {
        "extracted": ext_survived,
        "both": either,
        "shipped": either,
        LISTED_ARM: either,
    }.get(arm, raw_survived)
    by_kind = ""
    if "memory.search" in ISOLATED_OPS.get(arm, ()) or arm in SHIPPED_ARMS:
        if "fact" in reached:
            by_kind = "fact"
        elif reached & {"chunk", "summary"}:
            by_kind = "chunk_or_summary_only"
        else:
            by_kind = "none"
    return {
        "evidence_touched": bool(reached) if has_gold else None,
        "evidence_by_kind": by_kind if has_gold else "",
        "first_search_gold": first_gold if has_gold else None,
        "first_search_gold_match": first_match,
        "survived_construction": survived if has_gold else None,
        "gold_truncated": any(
            state.turn_chars.get(r, 0) > EMBEDDED_EXCERPT_CHARS for r in q.gold_refs
        ),
        "turn_reached": any(e["refs"] for e in (*trace, *hooks)),
    }


# ---------------------------------------------------------------- proofs


def proofs(
    rows: Sequence[Mapping[str, Any]], items: Sequence[Mapping[str, Any]], plan: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Per arm, whether the treatment ran: its calls answered, it used only its
    own ops, and a raw arm read the turns. A failed proof withholds that arm. The
    shares count questions, a majority over one question's repeats (a LongMemEval
    question is its own item; a BEAM item is a chat of many questions)."""
    receipts = {i["item"] for i in items}
    samples = {AA_ARM: plan["aa_items"], LISTED_ARM: plan.get("listing_items") or []}
    unit = "questions" if any(len(qs) > 1 for qs in plan["questions"].values()) else "items"
    out: dict[str, dict[str, Any]] = {}
    for arm in arms_of(plan):
        arm_rows = [r for r in rows if r["arm"] == arm]
        expected = set(samples.get(arm, plan["items"]))
        answered = len({r["question"] for r in arm_rows})
        # Loom calls: a shipped arm's tool searches and refused writes never reached Loom.
        calls = [
            e
            for r in arm_rows
            for e in r["trace"]
            if e.get("tool") != TOOL_SEARCH and not e.get("write_refused")
        ]
        errors = [e for e in calls if e["is_error"]]
        rate = len(errors) / len(calls) if calls else 0.0
        proof: dict[str, Any] = {
            "receipts": f"{len(expected & receipts)}/{len(expected)}",
            "calls": len(calls),
            "tool_error_rate": round(rate, 4),
            "tool_error_codes": dict(Counter(str(e.get("error_code") or "error") for e in errors)),
            "passed": True,
            "detail": "",
            "used": "",
        }
        refused = sorted(
            {
                f
                for e in calls
                if e.get("forced_field_refused")
                for f in e.get("refused_fields") or []
            }
        )
        if refused:
            proof.update(
                passed=False,
                detail=f"tool_errors: the server refused the forced field {', '.join(refused)}",
            )
        elif rate > TOOL_ERROR_LIMIT:
            top = Counter(f"{e.get('error_code')} {str(e.get('excerpt', ''))[:80]}" for e in errors)
            listed = "; ".join(f"{text} ×{n}" for text, n in top.most_common(3))
            proof.update(
                passed=False,
                detail=f"tool errors {100 * rate:.1f}% of calls, {100 * TOOL_ERROR_LIMIT:.0f}% "
                f"allowed; top: {listed}",
            )
        memory_ops = sum(e["op"].startswith("memory.") for e in calls)
        conversation_ops = sum(e["op"].startswith("conversation.") for e in calls)
        if arm == "extracted":
            used = _questions_with(arm_rows, lambda e: e["op"] == "memory.search")
            proof["used"] = (
                f"memory.search {len(used)}/{answered}, conversation ops {conversation_ops}"
            )
            if conversation_ops:
                proof.update(passed=False, detail="isolation: extracted called a conversation op")
        elif arm in (GATE_B, AA_ARM):
            used = _questions_with(
                arm_rows, lambda e: e["op"].startswith("conversation."), majority=True
            )
            proof["used"] = f"conversation op {len(used)}/{answered}, memory ops {memory_ops}"
            if memory_ops:
                proof.update(passed=False, detail=f"isolation: {arm} called a memory op")
            elif answered and len(used) < CONVERSATION_PROOF_SHARE * answered:
                proof.update(
                    passed=False,
                    detail=f"conversation op on {100 * len(used) / answered:.0f}% of {unit}, "
                    f"{100 * CONVERSATION_PROOF_SHARE:.0f}% needed",
                )
        elif arm == "both":
            mem = _questions_with(arm_rows, lambda e: e["op"] == "memory.search")
            conv = _questions_with(arm_rows, lambda e: e["op"].startswith("conversation."))
            proof["used"] = f"used both {len(mem & conv)}/{answered}"
        elif arm in SHIPPED_ARMS:
            reached = _questions_where(arm_rows, lambda r: bool(r["turn_reached"]), majority=True)
            channels = delivery_channels(arm_rows)
            counts = ", ".join(f"{name} {n}/{answered}" for name, n in channels.items())
            proof["used"] = f"turn reached {len(reached)}/{answered} ({counts})"
            if answered and len(reached) < TURN_REACHED_SHARE * answered:
                proof.update(
                    passed=False,
                    detail=f"turns reached the model on {100 * len(reached) / answered:.0f}%: "
                    f"{counts}",
                )
        out[arm] = proof
    return out


def _questions_with(
    rows: Sequence[Mapping[str, Any]],
    test: Callable[[Mapping[str, Any]], bool],
    majority: bool = False,
) -> set[str]:
    """Questions where a call passes `test`: in any row, or with `majority` in most
    repeats."""
    return _questions_where(rows, lambda r: any(test(e) for e in r["trace"]), majority)


def _questions_where(
    rows: Sequence[Mapping[str, Any]],
    test: Callable[[Mapping[str, Any]], bool],
    majority: bool = False,
) -> set[str]:
    """Questions where a row passes `test`: in any row, or with `majority` in most
    repeats."""
    hits: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        hits[r["question"]].append(test(r))
    if majority:
        return {i for i, flags in hits.items() if sum(flags) * 2 > len(flags)}
    return {i for i, flags in hits.items() if any(flags)}


def _bare(tool: str) -> str:
    return tool.removeprefix(claude_code()["tool_prefix"])


def delivery_channels(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Questions, per channel, where a turn's ref reached a shipped model: a hook's text,
    a `loom_search` result, a `loom_op` conversation op, or none of them."""

    def hook(r: Mapping[str, Any]) -> bool:
        return any(h["refs"] for h in (r.get("hooks") or {}).values())

    def search(r: Mapping[str, Any]) -> bool:
        return any(e["refs"] for e in r["trace"] if _bare(e["tool"]) in TURN_TOOLS)

    def loom_op(r: Mapping[str, Any]) -> bool:
        return any(
            e["refs"]
            for e in r["trace"]
            if _bare(e["tool"]) == "loom_op" and e["op"].startswith("conversation.")
        )

    questions = {r["question"] for r in rows}
    found = {
        name: _questions_where(rows, test)
        for name, test in (
            ("hook block", hook),
            ("loom_search refs", search),
            ("loom_op conversation.*", loom_op),
        )
    }
    found["none"] = questions - set().union(*found.values())
    return {name: len(ids) for name, ids in found.items()}


def wrong_tool_rate(rows: Sequence[Mapping[str, Any]]) -> float | None:
    """Among loops on a question whose gold is a turn, the share whose first Loom call
    went to a tool that cannot return turns."""
    firsts = [
        next((e for e in r["trace"] if e["tool"] != TOOL_SEARCH), None)
        for r in rows
        if r["qtype"] == "single-session-assistant"
    ]
    return share(not _returns_turns(e) for e in firsts if e is not None)


def _returns_turns(call: Mapping[str, Any]) -> bool:
    """Whether a Loom call can return a past turn: `loom_search`,
    `loom_conversation_search`, or `loom_op` running a conversation op."""
    tool = _bare(call["tool"])
    return tool in TURN_TOOLS or (tool == "loom_op" and call["op"].startswith("conversation."))


# ---------------------------------------------------------------- gates and summaries


def outcomes(
    rows: Iterable[Mapping[str, Any]], arm: str, kind: str = "majority"
) -> dict[str, list[Any]]:
    """question -> the arm's judged outcome per repeat, in repeat order: its labels under
    the majority gate ("ERROR" for an unjudged answer), its scores under the score gate
    (None for an unjudged answer). A LongMemEval question is its own item."""
    out: dict[str, list[Any]] = defaultdict(list)
    for r in sorted(rows, key=lambda r: r["repeat"]):
        if r["arm"] == arm:
            out[r["question"]].append(r["score"] if kind == "score" else (r["label"] or "ERROR"))
    return dict(out)


def accuracy(values: Mapping[str, Sequence[Any]], kind: str) -> float | None:
    """An arm's figure over its questions: the share whose majority label is CORRECT, or
    the mean of each question's mean score (a question with no judged score left out)."""
    if kind == "score":
        per_question = (mean(s for s in v if s is not None) for v in values.values())
        return mean(m for m in per_question if m is not None)
    return share(_majority_correct(v) for v in values.values())


def plan_questions(plan: Mapping[str, Any], item_ids: Iterable[str]) -> list[str]:
    """The questions of these items, in plan order: the units every comparison pairs."""
    return [q for i in item_ids for q in plan["questions"][i]]


def interval(g: Mapping[str, Any]) -> tuple[float, float, float]:
    """(Δ, lb, ub) in pp, the calibrated figures when the gate was calibrated."""
    c = g.get("calibration")
    if c:
        return c["delta_pp"], c["lb_pp"], c["ub_pp"]
    return g["delta_pp"], g["lb_pp"], g["ub_pp"]


def broken_questions(
    plan: Mapping[str, Any], items: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, str], dict[str, str]]:
    """Each planned question's item (its cluster), and why each question of a broken item
    is broken: a broken item breaks every question it holds."""
    item_of = {q: i for i in plan["items"] for q in plan["questions"][i]}
    broken_items = {i["item"]: i["broken"] for i in items if i["broken"]}
    broken = {q: broken_items[i] for q, i in item_of.items() if i in broken_items}
    return item_of, broken


def _majority_correct(labels: Sequence[str]) -> bool:
    return majority_label(list(labels)) == "CORRECT"


def _judged(value: Any) -> bool:
    """A label or score the judge gave (a score of 0 is one)."""
    return value is not None and value != ""


def analyse(
    plan: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    fc_rows: Sequence[Mapping[str, Any]],
    *,
    calibration: Mapping[str, Any] | None,
    questions_per_namespace: float = 1,
    failure_limit: float = DEFAULT_FAILURE_LIMIT,
) -> dict[str, Any]:
    """Every figure the report prints, from the run's own files. Proofs come first: an
    arm whose proof failed enters no comparison. A comparison pairs questions: each
    resamples with its item, and a broken item breaks every question it holds."""
    arms = arms_of(plan)
    kind = plan["gate"]["kind"]
    expected = plan_questions(plan, plan["items"])
    # A descriptive plan has no margin: its interval is read against 0, with no verdict.
    margin = float(plan["gate"]["margin_pp"] or 0.0)
    item_of, broken = broken_questions(plan, items)
    broken_items = {i["item"]: i["broken"] for i in items if i["broken"]}
    values = {arm: outcomes(rows, arm, kind) for arm in arms}
    cal = None
    if calibration:
        cal = JudgeCalibration(
            tpr=float(calibration["tpr"]),
            fpr=float(calibration["fpr"]),
            n_pos=int(calibration["n_pos"]),
            n_neg=int(calibration["n_neg"]),
            judge_model=str(calibration.get("judge_model", "")),
        )
    proof = proofs(rows, items, plan)
    failed = {a: p["detail"] for a, p in proof.items() if not p["passed"]}

    def gate(a: str, b: str, keys: Sequence[str], **kw: Any) -> GateResult | WithheldResult | str:
        """B − A on the questions `keys`, or why it was withheld before any comparison."""
        for arm in (a, b):
            if arm not in arms:
                return f"{arm} not planned"
            if arm in failed:
                return f"proof_failed {arm} ({failed[arm]})"
        wanted = set(keys)  # the gate reads every outcome it gets, so only these questions'
        broken_here = {q: r for q, r in broken.items() if q in wanted}
        compare: Callable[..., GateResult | WithheldResult] = paired_gate
        if kind == "score":
            compare = paired_score_gate
            kw.pop("calibration", None)  # the correction is defined for labels only
        return compare(
            {q: v for q, v in values[a].items() if q in wanted},
            {q: v for q, v in values[b].items() if q in wanted},
            expected=keys,
            clusters=item_of,
            broken_a=broken_here,
            broken_b=broken_here,
            failure_limit=failure_limit,
            confirm_few_clusters=int(plan["gate"]["few_clusters"]),
            **kw,
        )

    # The A/A band: measured on the sample, scaled to the gate's n (half-width ∝ 1/√n).
    band, band_note, aa = DEFAULT_BAND_PP, "band not measured at this n", None
    measured = DEFAULT_BAND_PP  # unscaled: the listing comparison runs on the A/A's n
    if AA_ARM in arms and plan["aa_items"]:
        aa = gate(GATE_B, AA_ARM, plan_questions(plan, plan["aa_items"]), min_delta_pp=0.0)
        if isinstance(aa, GateResult):
            measured = band_from_null(aa)
            band = round(measured * math.sqrt(aa.n / max(1, len(expected))), 2)
            band_note = f"A/A ±{measured:.1f} at n={aa.n}, scaled to n={len(expected)}"
    main = gate(GATE_A, GATE_B, expected, band_pp=band, min_delta_pp=margin, calibration=cal)
    # Under the score gate each question already enters as its mean over repeats.
    mean_gate: GateResult | WithheldResult | str | None = (
        _reason(main) if kind == "majority" else None
    )
    unchanged: GateResult | WithheldResult | str = _reason(main)
    changed = {r["item"] for r in rows if r.get("store_changed")}
    if isinstance(main, GateResult):
        if kind == "majority":
            means = {
                arm: {k: [mean_labels(v)] for k, v in values[arm].items()}
                for arm in (GATE_A, GATE_B)
            }
            mean_gate = paired_score_gate(
                means[GATE_A],
                means[GATE_B],
                expected=expected,
                broken_a=broken,
                broken_b=broken,
                band_pp=band,
                min_delta_pp=margin,
                failure_limit=failure_limit,
            )
        keep = [q for q in expected if item_of[q] not in changed]
        unchanged = gate(GATE_A, GATE_B, keep, band_pp=band, min_delta_pp=margin, calibration=cal)
    both_a = gate(GATE_A, "both", expected, band_pp=band, min_delta_pp=0.0)
    both_b = gate(GATE_B, "both", expected, band_pp=band, min_delta_pp=0.0)
    clearly = all(isinstance(g, GateResult) and g.lb_pp > 0 for g in (both_a, both_b))
    shipped_both = gate("both", "shipped", expected, band_pp=band, min_delta_pp=0.0)
    listing_ids = list(plan.get("listing_items") or [])
    listing_questions = plan_questions(plan, listing_ids)
    listed = gate("shipped", LISTED_ARM, listing_questions, band_pp=measured, min_delta_pp=0.0)
    rows_by_item: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        rows_by_item[r["item"]].append(r)
    item_by_id = {i["item"]: i for i in items}
    stats = {
        arm: arm_summary(arm, plan, item_by_id, rows_by_item, questions_per_namespace)
        for arm in arms
    }
    gating = [v for arm in (GATE_A, GATE_B) for v in values.get(arm, {}).values()]
    first = "score" if kind == "score" else "label"
    again = f"rejudge_{first}"
    rejudged = [r for r in rows if _judged(r.get(again)) and _judged(r.get(first))]
    return {
        "proofs": proof,
        "band_pp": band,
        "band_note": band_note,
        "gate": _as_dict(main),
        "mean_gate": None if mean_gate is None else _as_dict(mean_gate),
        "store_changed_share": len(changed) / max(1, len(rows_by_item)),
        "unchanged_gate": _as_dict(unchanged),
        "both_minus_extracted": _as_dict(both_a),
        "both_minus_raw_sessions": _as_dict(both_b),
        "both_clearly_best": clearly,
        "shipped_minus_both": _as_dict(shipped_both) if "shipped" in arms else None,
        "listing": _listing_comparison(plan, rows, listed, measured) if listing_ids else None,
        "aa": _as_dict(aa) if aa is not None else None,
        "full_context": _full_context_comparison(values.get(GATE_B, {}), fc_rows, broken),
        "arms": stats,
        "per_type": per_type(rows, plan),
        # Two fractional scores of one question almost always differ: no flip rate.
        "loop_flip_rate": flip_rate(gating) if kind == "majority" else None,
        "judge_flip_rate": share(r[again] != r[first] for r in rejudged),
        "latency": latency(rows, plan),
        "break_even": break_even(stats, str(plan["model"])),
        "broken": dict(Counter(broken_items.values())),
        "items_done": len(items),
    }


def _listing_comparison(
    plan: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    g: GateResult | WithheldResult | str,
    band: float,
) -> dict[str, Any]:
    """shipped_listed − shipped on the listing items, with what the added tool changed."""
    ids = set(plan["listing_items"])
    by_arm = {a: [r for r in rows if r["arm"] == a and r["item"] in ids] for a in SHIPPED_ARMS}
    added = plan["arms"][LISTED_ARM]["added"]
    return {
        "gate": _as_dict(g),
        "band_pp": band,
        "items": len(ids),
        "wrong_tool_rate": {a: wrong_tool_rate(rs) for a, rs in by_arm.items()},
        "calls": {a: mean(r["calls"] for r in rs) for a, rs in by_arm.items()},
        "added_tokens": [
            round(added["reminder_chars"] / CHARS_PER_TOKEN),
            round(added["definition_chars"] / CHARS_PER_TOKEN),
        ],
    }


def _reason(g: GateResult | WithheldResult | str) -> str:
    if isinstance(g, str):
        return g
    return g.reason if isinstance(g, WithheldResult) else ""


def _as_dict(g: GateResult | WithheldResult | str) -> dict[str, Any]:
    """A comparison as the record stores it; a pre-comparison refusal as withheld."""
    if isinstance(g, str):
        return {"verdict": "withheld", "reason": g}
    return g.as_dict()


def _full_context_comparison(
    raw: Mapping[str, list[str]], fc_rows: Sequence[Mapping[str, Any]], broken: Mapping[str, str]
) -> dict[str, Any] | None:
    """full_context − raw_sessions on the items both hold (descriptive)."""
    fc = {r["question_id"]: [r.get("judge_label") or "ERROR"] for r in fc_rows}
    common = [i for i in fc if i in raw]
    if not common:
        return None
    broken = {i: r for i, r in broken.items() if i in fc}
    return paired_gate(
        {i: raw[i] for i in common},
        {i: fc[i] for i in common},
        expected=common,
        broken_a=broken,
        broken_b=broken,
        min_delta_pp=0.0,
    ).as_dict()


def arm_summary(
    arm: str,
    plan: Mapping[str, Any],
    item_by_id: Mapping[str, Mapping[str, Any]],
    rows_by_item: Mapping[str, Sequence[Mapping[str, Any]]],
    qpn: float,
) -> dict[str, Any]:
    """The arm's row of the table, its decomposition and its cost per question. Cost
    figures come from items whose charge settled; the rest are counted as incomplete.
    The build is kept per namespace too (`_ns`): one build serves `qpn` questions."""
    kind = plan["gate"]["kind"]
    arm_rows = [r for rs in rows_by_item.values() for r in rs if r["arm"] == arm]
    values = outcomes(arm_rows, arm, kind)
    abst = {r["question"] for r in arm_rows if r["abstention"]}
    tail = set(plan["latency_tail_items"])
    walls = [r["wall_s"] for r in arm_rows if r["item"] in tail] or [r["wall_s"] for r in arm_rows]
    both_builds = ("raw", "extracted")
    sides = {"extracted": ("extracted",), "both": both_builds}.get(
        arm, both_builds if arm in SHIPPED_ARMS else ("raw",)
    )
    answered = {r["item"] for r in arm_rows}
    complete = [i for i in answered if item_by_id[i]["construction"]["complete"]]
    build_tok, build_usd, query_tok, query_usd, extraction, on_reads = [], [], [], [], [], 0
    for item_id in complete:
        c = item_by_id[item_id]["construction"]
        build_tok.append(sum(c[s]["tokens"] + c[s]["embed_tokens"] for s in sides))
        build_usd.append(sum(c[s]["cost_usd"] for s in sides))
        tok, cost, ops = _attributed_query(arm, rows_by_item[item_id], c["query"], hook_calls_of(c))
        query_tok.append(tok)
        query_usd.append(cost)
        on_reads += bool(set(item_by_id[item_id]["server_models_on_reads"]) & ops)
        ing = item_by_id[item_id]["ingest"]
        extraction.append((ing["tokens_in"], ing["tokens_out"], ing["cached_tokens_in"]))
    loop_tok = mean(r["in_tok"] + r["out_tok"] for r in arm_rows) or 0.0
    modelled = mean(r["modelled_usd"] for r in arm_rows) or 0.0
    observed = mean(r["observed_usd"] for r in arm_rows) or 0.0
    b_tok_ns, b_usd_ns = mean(build_tok) or 0.0, mean(build_usd) or 0.0
    b_tok, b_usd = b_tok_ns / qpn, b_usd_ns / qpn
    q_tok, q_usd = mean(query_tok) or 0.0, mean(query_usd) or 0.0
    acc = accuracy(values, kind)
    kinds = Counter(r["evidence_by_kind"] for r in arm_rows if r["evidence_by_kind"])
    matches = Counter(
        r["first_search_gold_match"] for r in arm_rows if r["first_search_gold_match"]
    )
    return {
        "items": len(answered),
        "acc": acc,
        "abst": accuracy({q: v for q, v in values.items() if q in abst}, kind),
        "calls": mean(r["calls"] for r in arm_rows),
        "turns": mean(r["turns"] for r in arm_rows),
        "in_tok": mean(r["in_tok"] for r in arm_rows),
        "cached": mean(r["cache_read"] for r in arm_rows),
        "out_tok": mean(r["out_tok"] for r in arm_rows),
        "build_tok": b_tok,
        "build_tok_ns": b_tok_ns,
        "p50s": percentile(walls, 50),
        "p95s": percentile(walls, 95),
        "incomplete_items": len(answered) - len(complete),
        "survived": share(r["survived_construction"] for r in arm_rows),
        "gold_truncated": share(
            r["gold_truncated"] for r in arm_rows if r["survived_construction"] is not None
        ),
        "evidence_touched": share(r["evidence_touched"] for r in arm_rows),
        "first_search_gold": share(r["first_search_gold"] for r in arm_rows),
        "first_search_gold_match": {k: v / sum(matches.values()) for k, v in matches.items()},
        "correct_given_reached": _given_reached(arm_rows, kind),
        "evidence_by_kind": {k: v / sum(kinds.values()) for k, v in kinds.items()},
        "tokens_per_question": b_tok + loop_tok + q_tok,
        "loop_tok": loop_tok + q_tok,
        "build_usd": b_usd,
        "build_usd_ns": b_usd_ns,
        "query_usd_modelled": modelled + q_usd,
        "modelled_usd": b_usd + modelled + q_usd,
        "observed_usd": b_usd + observed + q_usd,
        "utility_q1": _utility(acc, b_usd_ns, modelled + q_usd, 1),
        "utility_q10": _utility(acc, b_usd_ns, modelled + q_usd, 10),
        "server_model_on_reads": on_reads / len(complete) if complete else None,
        "extraction_tokens": [mean(x) or 0.0 for x in zip(*extraction, strict=True)]
        if extraction
        else [0.0, 0.0, 0.0],
        **(shipped_summary(arm_rows) if arm in SHIPPED_ARMS else {}),
    }


def _given_reached(rows: Sequence[Mapping[str, Any]], kind: str) -> float | None:
    """Over the loops that touched the evidence: the share judged CORRECT, or their mean
    score."""
    reached = [r for r in rows if r["evidence_touched"]]
    if kind == "score":
        return mean(r["score"] for r in reached if r["score"] is not None)
    return share(r["label"] == "CORRECT" for r in reached)


def shipped_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """A shipped arm's hook sizes and times, and how turns reached its model."""
    hooks = [r["hooks"] for r in rows if r.get("hooks")]
    outs = {e: [h[e] for h in hooks if e in h] for e in ("SessionStart", "UserPromptSubmit")}
    questions = len({r["question"] for r in rows}) or 1
    return {
        "hook": {
            "recall_block": share(h.get("UserPromptSubmit", {}).get("chars", 0) > 0 for h in hooks),
            "tokens": mean(sum(o["chars"] for o in h.values()) / CHARS_PER_TOKEN for h in hooks),
            "p95_s": {
                e: (percentile([o["ms"] for o in os_], 95) or 0.0) / 1000 if os_ else None
                for e, os_ in outs.items()
            },
            "timed_out": sum(o["timed_out"] for os_ in outs.values() for o in os_),
            "previewed": sum(o["previewed"] for os_ in outs.values() for o in os_),
        },
        "delivery": {
            "turn_reached": share(r["turn_reached"] for r in rows),
            "channels": {
                k: n / questions for k, n in delivery_channels(rows).items() if k != "none"
            },
            "first_turn_loom_call": share(r["first_turn_loom_call"] for r in rows),
            "writes_refused": sum(r["writes_refused"] for r in rows),
        },
    }


def _attributed_query(
    arm: str,
    item_rows: Sequence[Mapping[str, Any]],
    query: Mapping[str, Mapping[str, Any]],
    hook_calls: Mapping[str, int] | None = None,
) -> tuple[float, float, set[str]]:
    """The arm's share of one item's query-side server tokens and cost, per question, and
    the ops the arm called. Each op's figures are split by the arm's share of the calls
    to it. `hook_calls` are the calls no tool sent (the shipped arms' hooks): they are
    split evenly over the shipped loops."""
    calls: Counter[tuple[str, str]] = Counter()
    for r in item_rows:
        for e in r["trace"]:
            calls[(r["arm"], e["op"])] += 1
    loops = sum(1 for r in item_rows if r["arm"] == arm) or 1
    shipped_loops = sum(1 for r in item_rows if r["arm"] in SHIPPED_ARMS)
    by_hooks_of = dict(hook_calls or {}) if shipped_loops else {}
    called = {o for (a, o) in calls if a == arm}
    tok = cost = 0.0
    for op, figures in query.items():
        by_hooks = by_hooks_of.get(op, 0)
        total = sum(n for (_, o), n in calls.items() if o == op) + by_hooks
        if not total:
            continue
        mine = float(calls[(arm, op)])
        if arm in SHIPPED_ARMS and by_hooks:
            mine += by_hooks * loops / shipped_loops
            called.add(op)
        part = mine / total
        tok += part * (figures["tokens"] + figures["embed_tokens"])
        cost += part * figures["cost_usd"]
    return tok / loops, cost / loops, called


def hook_calls_of(construction: Mapping[str, Any]) -> dict[str, int]:
    """Per query op, the calls cost.summary counted beyond what the harness and the tools
    sent to the namespace: the shipped arms' hooks sent them."""
    sent = construction.get("sent") or {}
    return {
        op: extra
        for op, figures in construction["query"].items()
        if (extra := int(figures.get("ops") or 0) - int(sent.get(op) or 0)) > 0
    }


def _utility(acc: float | None, build_usd_ns: float, query_usd: float, q: int) -> float | None:
    """Accuracy points per modelled dollar per question, at Q questions per namespace."""
    per_question = build_usd_ns / q + query_usd
    if acc is None or per_question <= 0:
        return None
    return 100 * acc / per_question


def per_type(rows: Sequence[Mapping[str, Any]], plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Accuracy per question type (abstention questions also as their own group) for the
    gating arms, with the plan's expectation and whether it held."""
    kind = plan["gate"]["kind"]
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[r["qtype"]].append(r)
        if r["abstention"] and r["qtype"] != "abstention":  # BEAM names the type itself
            groups["abstention"].append(r)
    out = []
    for qtype in sorted(groups):
        accs = {arm: accuracy(outcomes(groups[qtype], arm, kind), kind) for arm in (GATE_B, GATE_A)}
        expected = plan["expectations"].get(qtype, "")
        held = None
        if expected and None not in accs.values():
            raw, ext = accs[GATE_B], accs[GATE_A]
            held = raw >= ext if expected == "raw>=extracted" else ext >= raw  # type: ignore[operator]
        out.append({"qtype": qtype, **accs, "expected": expected, "held": held})
    return out


def latency(rows: Sequence[Mapping[str, Any]], plan: Mapping[str, Any]) -> dict[str, Any]:
    tail = set(plan["latency_tail_items"])
    answered = {r["item"] for r in rows}
    out: dict[str, Any] = {
        "tail_items": len(tail & answered),
        "loaded_items": len(answered - tail),
        "tail": {},
        "all": {},
    }
    for arm in arms_of(plan):
        arm_rows = [r for r in rows if r["arm"] == arm]
        t = [r["wall_s"] for r in arm_rows if r["item"] in tail]
        a = [r["wall_s"] for r in arm_rows]
        out["tail"][arm] = (percentile(t, 50), percentile(t, 95))
        out["all"][arm] = (percentile(a, 50), percentile(a, 95))
    modes: dict[str, list[int]] = defaultdict(list)
    inflight = []
    for r in rows:
        for e in r["trace"]:
            inflight.append(e["ingest_inflight"])
            if e["op"] == "conversation.search" and r["item"] in tail:
                modes[e.get("search_mode", "default")].append(e["latency_ms"])
    out["search_modes"] = {
        m: (percentile(v, 50), percentile(v, 95)) for m, v in sorted(modes.items())
    }
    out["mean_ingest_inflight"] = mean(inflight)
    return out


def break_even(arms: Mapping[str, Mapping[str, Any]], model: str) -> dict[str, str] | None:
    """Questions per namespace at which raw_sessions and extracted cost the same, in
    tokens and in modelled dollars, and with extraction re-priced at a cheaper model. A
    namespace's build is paid once; its queries once per question."""
    if GATE_A not in arms or GATE_B not in arms:
        return None
    e, r = arms[GATE_A], arms[GATE_B]
    tokens = _break_even(e["build_tok_ns"], e["loop_tok"], r["build_tok_ns"], r["loop_tok"])
    dollars = _break_even(
        e["build_usd_ns"], e["query_usd_modelled"], r["build_usd_ns"], r["query_usd_modelled"]
    )
    price_only = ""
    if is_priced(PRICE_ONLY_MODEL):
        tin, tout, cached = (int(x) for x in e["extraction_tokens"])  # one item's extraction
        repriced = (
            e["build_usd_ns"]
            - extraction_cost_usd(model, tin, tout, cached)
            + extraction_cost_usd(PRICE_ONLY_MODEL, tin, tout, cached)
        )
        price_only = _break_even(
            max(0.0, repriced), e["query_usd_modelled"], r["build_usd_ns"], r["query_usd_modelled"]
        )
    return {"tokens": tokens, "dollars": dollars, "price_only": price_only}


def _break_even(build_e: float, query_e: float, build_r: float, query_r: float) -> str:
    if build_r <= build_e and query_r <= query_e:
        return "never (raw cheaper at every Q)"
    if build_r >= build_e and query_r >= query_e:
        return "never (extracted cheaper at every Q)"
    q = (build_e - build_r) / (query_r - query_e)
    cheaper = "raw" if build_r < build_e else "extracted"
    return f"Q = {q:.1f} ({cheaper} cheaper below it)"


# ---------------------------------------------------------------- report


def _cell(value: float | None, fmt: str) -> str:
    return "—" if value is None else format(value, fmt)


def _gate_text(g: Mapping[str, Any] | None) -> str:
    if not g or g.get("verdict") == "withheld":
        return f"withheld ({(g or {}).get('reason', 'not run')})"
    d, lb, ub = interval(g)
    return f"Δ {pp(d)} pp [lb {pp(lb)}, ub {pp(ub)}]"


def report(record: Mapping[str, Any]) -> str:
    """The report text, line for line as running.md's "Reading the report" explains it."""
    plan, a = record["plan"], record["analysis"]
    stage, arms = plan["stage"], arms_of(plan)
    fc_state = record.get("full_context") or {}
    figure = "acc" if plan["gate"]["kind"] == "majority" else "score"  # BEAM: mean rubric score
    lines = [
        f"{record['title']} (n={len(plan['items'])}, repeats {plan['gate']['repeats']}, strong "
        f"reader {plan['model']}) | stage {stage} | plan {record['plan_sha256'][:6]}… "
        f"| org {plan['org']}",
        f"{'arm':<16}{figure:<7}{'abst':<7}{'calls':<7}{'turns':<7}{'in_tok':<9}{'cached':<9}"
        f"{'out_tok':<9}{'build_tok':<11}{'primer+hook*':<14}{'p50s':<6}p95s",
    ]
    for arm in arms:
        s = a["arms"][arm]
        proof = a["proofs"][arm]
        if not proof["passed"]:
            lines.append(f"{arm:<16}withheld: proof_failed {proof['detail']}")
            continue
        build = _cell(s["build_tok"], ",.0f")
        if s["incomplete_items"] and s["incomplete_items"] > 0.05 * max(1, s["items"]):
            build = "incomplete"
        sample = arm in (AA_ARM, LISTED_ARM)
        suffix = f"   ({s['items']} items)" if sample else ""
        hook = _cell(s["hook"]["tokens"], ",.0f") if arm in SHIPPED_ARMS else "—"
        lines.append(
            f"{arm:<16}{pct(s['acc']):<7}{pct(s['abst']):<7}{_cell(s['calls'], '.1f'):<7}"
            f"{_cell(s['turns'], '.1f'):<7}{_cell(s['in_tok'], ',.0f'):<9}"
            f"{_cell(s['cached'], ',.0f'):<9}"
            f"{_cell(s['out_tok'], ',.0f'):<9}{build:<11}{hook:<14}{_cell(s['p50s'], '.1f'):<6}"
            f"{_cell(s['p95s'], '.1f')}{suffix}"
        )
    if plan["full_context"]:
        lines.append(_full_context_row(record, fc_state))
    lines.append(
        f"* primer+hook tokens (first session in a namespace; {CHARS_PER_TOKEN} characters a token)"
    )
    for arm in arms:
        if not a["arms"][arm] or not a["proofs"][arm]["passed"] or arm == AA_ARM:
            continue
        lines += _arm_lines(arm, a["arms"][arm])
        if arm in SHIPPED_ARMS:
            lines += _shipped_lines(arm, a["arms"][arm])
    lines += _gate_lines(record)
    lines += _tail_lines(record)
    return "\n".join(lines) + "\n"


def _full_context_row(record: Mapping[str, Any], fc_state: Mapping[str, Any]) -> str:
    if fc_state.get("withheld"):
        return (
            f"{'full_context':<16}withheld (spend cap, {fc_state['done']}/{fc_state['rows']} rows)"
        )
    f = record.get("full_context_stats") or {}
    return (
        f"{'full_context':<16}{pct(f.get('acc')):<7}{pct(f.get('abst')):<7}{'—':<7}{'1':<7}"
        f"{_cell(f.get('in_tok'), ',.0f'):<9}{'0':<9}{_cell(f.get('out_tok'), ',.0f'):<9}{'0':<11}"
        f"{'—':<14}{'—':<6}—"
    )


def _match_rank(kv: tuple[str, float]) -> tuple[int, str]:
    return (MATCH_ORDER.index(kv[0]) if kv[0] in MATCH_ORDER else len(MATCH_ORDER), kv[0])


def _arm_lines(arm: str, s: Mapping[str, Any]) -> list[str]:
    parts = [f"survived {pct(s['survived'])}"]
    if arm != "extracted" and s["gold_truncated"]:
        parts[0] += (
            f" (gold turns over {EMBEDDED_EXCERPT_CHARS:,} chars {pct(s['gold_truncated'], 0)})"
        )
    first = f"first search gold {pct(s['first_search_gold'])}"
    if s["first_search_gold_match"]:
        first += (
            " ("
            + ", ".join(
                f"{k} {pct(v, 0)}"
                for k, v in sorted(s["first_search_gold_match"].items(), key=_match_rank)
            )
            + ")"
        )
    parts += [
        f"evidence touched {pct(s['evidence_touched'])}",
        first,
        f"correct given reached {pct(s['correct_given_reached'])}",
    ]
    if s["evidence_by_kind"]:
        kinds = s["evidence_by_kind"]
        parts.append(
            "evidence by kind: "
            + ", ".join(
                f"{k} {pct(kinds.get(k, 0.0), 0)}"
                for k in ("fact", "chunk_or_summary_only", "none")
            )
        )
    incomplete = f" ({s['incomplete_items']} items incomplete)" if s["incomplete_items"] else ""
    cost = (
        f"tokens {s['tokens_per_question']:,.0f} (build {s['build_tok']:,.0f} + loop "
        f"{s['loop_tok']:,.0f}) | modelled {usd(s['modelled_usd'])} | observed "
        f"{usd(s['observed_usd'])} | utility {_cell(s['utility_q1'], '.1f')} pts/$ at Q=1, "
        f"{_cell(s['utility_q10'], '.1f')} at Q=10 | server model on reads: "
        f"{pct(s['server_model_on_reads'], 0)} of items{incomplete}"
    )
    return [
        f"{arm:<13} decomposition: " + " | ".join(parts),
        f"{arm:<13} cost per question: {cost}",
    ]


def _shipped_lines(arm: str, s: Mapping[str, Any]) -> list[str]:
    h, d = s["hook"], s["delivery"]
    times = ", ".join(
        f"{e} p95 {_cell(t, '.1f')} s of {EVENT_TIMEOUT_S[e]:.0f} s" for e, t in h["p95_s"].items()
    )
    channels = ", ".join(f"{k} {pct(v, 0)}" for k, v in d["channels"].items())
    return [
        f"{arm:<13} hook: recall block on {pct(h['recall_block'], 0)} of questions | {times} | "
        f"timed out {h['timed_out']} | previewed {h['previewed']}",
        f"{arm:<13} delivery: turn reached {pct(d['turn_reached'])} ({channels}) | first model "
        f"turn called Loom unprompted {pct(d['first_turn_loom_call'], 0)} | writes refused "
        f"{d['writes_refused']}",
    ]


def _listing_line(listing: Mapping[str, Any], repeats: int) -> str:
    w, c = listing["wrong_tool_rate"], listing["calls"]
    reminder, definition = listing["added_tokens"]
    return (
        f"listing ({listing['items']} items × {repeats}): {LISTED_ARM} − shipped "
        f"{_gate_text(listing['gate'])} vs band ±{listing['band_pp']:.1f} | wrong-tool rate "
        f"{pct(w['shipped'], 0)} → {pct(w[LISTED_ARM], 0)} | calls {_cell(c['shipped'], '.1f')} → "
        f"{_cell(c[LISTED_ARM], '.1f')} | added tokens ≈{reminder} + ≈{definition} when loaded"
    )


def _gate_lines(record: Mapping[str, Any]) -> list[str]:
    a, plan = record["analysis"], record["plan"]
    g, margin_pp = a["gate"], plan["gate"]["margin_pp"]
    band = f"band ±{a['band_pp']:.1f} ({a['band_note']})"
    if g["verdict"] == "withheld":
        lines = [f"gate withheld: {g['reason']}"]
    elif margin_pp is None:
        lines = [
            f"descriptive {GATE_B} − {GATE_A}: {_gate_text(g)} | {band} | no margin, no verdict"
        ]
    else:
        cal = g.get("calibration")
        calibrated = f" calibrated (J {cal['youden']:.2f})" if cal else " uncalibrated"
        if plan["gate"]["kind"] == "score":
            calibrated = ""  # a score has no label rates to correct
        lines = [
            f"gate {GATE_B} − {GATE_A}: {_gate_text(g)}{calibrated} | margin {pp(margin_pp)} pp | "
            f"{band} | flip {pct(a['loop_flip_rate'])} | verdict {g['verdict']}"
        ]
        if a["mean_gate"] is not None:
            lines.append(f"mean over repeats: {_gate_text(a['mean_gate'])}")
    if g.get("small_sample"):  # the few-cluster test, under a verdict or a descriptive interval
        lines.append(_small_sample_line(g["small_sample"]).strip())
    if g["verdict"] != "withheld":
        lines.append(
            f"store changed during loops: {pct(a['store_changed_share'])} of items | gate on "
            f"unchanged items: {_gate_text(a['unchanged_gate'])}"
        )
    lines.append(
        f"both − extracted {_gate_text(a['both_minus_extracted'])} | both − raw_sessions "
        f"{_gate_text(a['both_minus_raw_sessions'])} | both clearly best: "
        f"{'yes' if a['both_clearly_best'] else 'no'}"
    )
    descriptive = []
    if a.get("shipped_minus_both") is not None:
        descriptive.append(f"shipped − both {_gate_text(a['shipped_minus_both'])}")
    fc_state = record.get("full_context") or {}
    if plan["full_context"]:
        if fc_state.get("withheld"):
            descriptive.append(
                f"full_context − raw_sessions: withheld (spend cap, {fc_state['done']}/"
                f"{fc_state['rows']} rows)"
            )
        else:
            descriptive.append(f"full_context − raw_sessions {_gate_text(a['full_context'])}")
    if a["aa"] is not None:
        aa = a["aa"]
        descriptive.append(
            "A/A withheld" if aa["verdict"] == "withheld" else f"A/A Δ {pp(aa['delta_pp'])} pp"
        )
    if descriptive:
        lines.append("descriptive: " + " | ".join(descriptive))
    if a.get("listing"):
        lines.append(_listing_line(a["listing"], int(plan["gate"]["repeats"])))
    types = []
    for t in a["per_type"]:
        cell = f"{t['qtype']} raw {pct(t[GATE_B])} / extracted {pct(t[GATE_A])}"
        if t["expected"]:
            held = {True: "held", False: "not held", None: "not measured"}[t["held"]]
            cell += f" (expected {t['expected'].replace('>=', '≥')}: {held})"
        types.append(cell)
    if types:
        # A score gate is BEAM's, whose question types are its abilities.
        label = "per ability" if plan["gate"]["kind"] == "score" else "per type"
        lines.append(f"{label}: " + " | ".join(types))
    lines.append(
        f"re-judge: judge flips {pct(a['judge_flip_rate'])} (gating arms, repeat 1) | loop flips "
        f"{pct(a['loop_flip_rate'])}"
    )
    return lines


def _seconds(pair: Sequence[float | None]) -> str:
    return f"{_cell(pair[0], '.1f')}/{_cell(pair[1], '.1f')} s"


def _tail_lines(record: Mapping[str, Any]) -> list[str]:
    a, plan = record["analysis"], record["plan"]
    lat = a["latency"]
    arms = [arm for arm in arms_of(plan) if arm != AA_ARM]
    modes = ", ".join(
        f"{m} {_cell(p[0], '.0f')}/{_cell(p[1], '.0f')} ms" for m, p in lat["search_modes"].items()
    )
    loaded = "latency (no loaded items to compare)"
    if lat["loaded_items"]:
        loaded = (
            f"latency, all items under ingest load (mean ingest_inflight "
            f"{_cell(lat['mean_ingest_inflight'], '.1f')}): "
            + " | ".join(f"{arm} {_seconds(lat['all'][arm])}" for arm in arms)
        )
    lines = [
        f"latency, {plural(lat['tail_items'], 'tail item')} with no ingest in flight: "
        + " | ".join(f"{arm} {_seconds(lat['tail'][arm])}" for arm in arms)
        + (f" | conversation.search {modes} (p50/p95)" if modes else ""),
        loaded,
    ]
    be = a["break_even"]
    if be:
        line = (
            f"break-even Q, raw_sessions vs extracted: tokens {be['tokens']} "
            f"| modelled $ {be['dollars']}"
        )
        if be["price_only"]:
            line += (
                f" | price only, extraction at {PRICE_ONLY_MODEL}: {be['price_only']} "
                "— price only, quality not measured"
            )
        lines.append(line)
    lines.append(_spend_line(record))
    lines.append(_next_line(record))
    if plan["stage"] == "pilot":
        lines += _pilot_lines(record)
    lines.append(PRODUCT_BODY_LINE.format(title=record["title"]))
    lines.append(INTERNAL_LINE)
    return lines


def _spend_line(record: Mapping[str, Any]) -> str:
    s = record["spend"]
    parts = [f"items {usd(s['items_usd'])}"]
    if record["plan"]["gate"]["kind"] == "majority":
        parts.append(f"calibration {usd(s['calibration_usd'])}")
    if record["plan"]["full_context"]:
        parts.append(f"full_context {usd(s['full_context_usd'])}")
    if s["interrupted_usd"]:
        parts.append(f"interrupted {usd(s['interrupted_usd'])}")
    withheld = "none"
    fc_state = record.get("full_context") or {}
    if record["withheld"]:
        withheld = "; ".join(w.removeprefix("withheld: ") for w in record["withheld"])
    elif fc_state.get("withheld"):
        withheld = (
            f"full_context after {fc_state['done']} of {fc_state['rows']} rows (spend cap; "
            "descriptive only)"
        )
    resumed = record.get("resumed") or []
    resumed_text = "no"
    if resumed:
        counted = sum(r["interrupted_usd"] for r in resumed)
        rerun = sum(r["items_rerun"] for r in resumed)
        resumed_text = (
            f"{len(resumed)}×, {usd(counted)} counted at reserved high figures for interrupted "
            f"work ({rerun} items rerun)"
        )
    return (
        f"spend: {usd(s['spent_usd'])} of {usd(s['cap_usd'])} cap ({record['cap_source_text']}) | "
        + ", ".join(parts)
        + f" | withheld: {withheld} | resumed: {resumed_text}"
    )


def _next_line(record: Mapping[str, Any]) -> str:
    """What comes after this stage: the next stage, then `decide` with every record path
    this run knows (its own; for BEAM 100K, the --spent-before record, the 500K one). A run
    in the make layout names the next stage with its OUT and LOOM_BASE_URL."""
    plan = record["plan"]
    out = Path(record["out"])
    own = shlex.quote(f"{out}/record.json")
    lme, beam_500k, beam_100k = "<lme record>", "<BEAM 500K record>", "<BEAM 100K record>"

    def stage(name: str) -> str:
        if out.name != make_folder(plan):
            return f"{MAKE_TARGET} STAGE={name}"
        return _make_command({"stage": name}, record["base_url"], out.parent, resume=False)

    if plan["stage"] == "pilot":
        return f"next: the lme stage ({stage('lme')}), which reads this record first"
    if plan["stage"] == "lme":
        return (
            f"next: the BEAM stage ({stage('beam')}), then {DECIDE_COMMAND} {own} "
            f"--beam-500k {beam_500k} --beam-100k {beam_100k} (without the --beam flags when "
            "BEAM is skipped)"
        )
    if plan["scale"] == "500K":
        return (
            f"next: the BEAM 100K run, then {DECIDE_COMMAND} {lme} --beam-500k {own} "
            f"--beam-100k {beam_100k}"
        )
    seeded = record.get("spent_before") or []
    beam_500k = shlex.quote(seeded[0]) if seeded else beam_500k
    return f"next: {DECIDE_COMMAND} {lme} --beam-500k {beam_500k} --beam-100k {own}"


def _pilot_lines(record: Mapping[str, Any]) -> list[str]:
    a, plan, ing = record["analysis"], record["plan"], record["ingest_totals"]
    proof_parts = []
    for arm in arms_of(plan):
        p = a["proofs"][arm]
        proof_parts.append(f"{arm} {p.get('used', '')}".rstrip())
    errors = " | ".join(
        f"{arm} {100 * a['proofs'][arm]['tool_error_rate']:.1f}%" for arm in arms_of(plan)
    )
    return [
        "proofs: " + " | ".join(proof_parts),
        f"tool errors: {errors} (limit {100 * TOOL_ERROR_LIMIT:.0f}%)",
        f"ingest: {ing['turns_stored']:,} turns stored "
        f"({ing['logging_disabled']} logging_disabled), "
        f"{ing['written']:,} memories; thread_id = extraction session_id on "
        f"{ing['thread_id_matches']}/{ing['items']} items | imports {ing['imports_per_s']:.0f}/s | "
        f"{ing['s_per_extraction']:.1f} s per extraction",
        f"cache check: first requests at or above the cacheable minimum wrote cache on "
        f"{pct(record['cache_check'], 0)}",
        f"transcripts: {record['out']}/transcripts/<arm>/ ({record['transcripts']} per arm)",
        "This pilot is a smoke test: at n=30 a same-config pair swings about ±13 pp.",
    ]


# ---------------------------------------------------------------- record


def ingest_totals(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    ing = [i["ingest"] for i in items]
    calls = sum(x["extraction_calls"] for x in ing)
    import_s = sum(x["import_s"] for x in ing)
    turns = sum(x["turns_sent"] for x in ing)
    return {
        "items": len(ing),
        "turns_stored": sum(x["turns_stored"] for x in ing),
        "logging_disabled": sum(x["reasons"].get("logging_disabled", 0) for x in ing),
        "written": sum(x["written"] for x in ing),
        "thread_id_matches": sum(bool(x["thread_id_matches"]) for x in ing),
        "imports_per_s": turns / import_s if import_s else 0.0,
        "s_per_extraction": sum(x["extraction_s"] for x in ing) / calls if calls else 0.0,
    }


def cache_check(rows: Sequence[Mapping[str, Any]], model: str) -> float | None:
    """Share of loops whose first request was long enough to cache and wrote the cache."""
    floor = MIN_CACHE_PREFIX.get(model_family(model), 1024)
    firsts = [r["requests"][0] for r in rows if r["requests"]]
    eligible = [
        f
        for f in firsts
        if f["in"] + f["cache_read"] + f["cache_write_5m"] + f["cache_write_1h"] >= floor
    ]
    return share(f["cache_write_5m"] + f["cache_write_1h"] > 0 for f in eligible)


def spend_breakdown(journal: Path) -> dict[str, float]:
    """This run's spend by kind, from its journal's settle lines."""
    out = {
        "items_usd": 0.0,
        "calibration_usd": 0.0,
        "full_context_usd": 0.0,
        "interrupted_usd": 0.0,
        "own_usd": 0.0,
    }
    for line in read_jsonl(journal):
        if line["op"] != "settle":
            continue
        amount = float(line["usd"])
        out["own_usd"] += amount
        if line.get("interrupted"):
            out["interrupted_usd"] += amount
        elif line["key"] == CALIBRATION_KEY:
            out["calibration_usd"] += amount
        elif line["key"].startswith("fc:"):
            out["full_context_usd"] += amount
        else:
            out["items_usd"] += amount
    return {k: round(v, 4) for k, v in out.items()}


def stage_health(record: Mapping[str, Any]) -> dict[str, Any]:
    a = record["analysis"]
    broken = a["broken"]
    planned = len(record["plan"]["items"])
    return {
        "plan_sha256": record["plan_sha256"],
        "gate_withheld": a["gate"].get("reason", "") if a["gate"]["verdict"] == "withheld" else "",
        "gate_verdict": a["gate"]["verdict"],
        "both_clearly_best": a["both_clearly_best"],
        "proofs_failed": {arm: p["detail"] for arm, p in a["proofs"].items() if not p["passed"]},
        "broken_share": sum(broken.values()) / max(1, planned),
        "broken": broken,
        "failure_limit": record["failure_limit"],
        "spend_cap_stop": record["spend_cap_stop"],
        "gate_items_done": a["items_done"],
        "gate_items": planned,
        "model_policy": next((w for w in record["withheld"] if "model_policy" in w), ""),
        "full_context_withheld": (record.get("full_context") or {}).get("withheld", ""),
    }


def stage_check(record: Mapping[str, Any], folder: Path) -> tuple[int, list[str]]:
    """Whether the next stage may start: (exit code, printed lines). The plan hash is read
    against the plan.json beside the record (the copy its run wrote)."""
    h = record["stage_health"]
    stage = record["plan"]["stage"]
    lines = []
    plan_file = folder / "plan.json"
    on_disk = hashlib.sha256(plan_file.read_bytes()).hexdigest() if plan_file.exists() else "none"
    if not h.get("plan_sha256") or h["plan_sha256"] != on_disk:
        lines.append(
            f"stage-check: not healthy: plan hash missing or different (record "
            f"{(h.get('plan_sha256') or 'none')[:12]}, plan file {on_disk[:12]})"
        )
    if h["model_policy"]:
        lines.append(f"stage-check: not healthy: withheld model_policy ({h['model_policy']})")
    if h["spend_cap_stop"] == "calibration":
        lines.append(
            "stage-check: not healthy: spend cap stopped the stage at the judge calibration, "
            f"before any gate item ({usd(record['spend']['spent_usd'])} of "
            f"{usd(record['spend']['cap_usd'])})"
        )
    elif h["spend_cap_stop"] == "items":
        lines.append(
            f"stage-check: not healthy: spend cap stopped the stage after {h['gate_items_done']} "
            f"of {h['gate_items']} gate items ({usd(record['spend']['spent_usd'])} of "
            f"{usd(record['spend']['cap_usd'])})"
        )
    if h["gate_withheld"] and not h["spend_cap_stop"] and not h["model_policy"]:
        lines.append(f"stage-check: not healthy: gate withheld ({h['gate_withheld']})")
    for arm, detail in h["proofs_failed"].items():
        lines.append(f"stage-check: not healthy: proof_failed {arm} ({detail})")
    if h["broken_share"] > h["failure_limit"]:
        reasons = ", ".join(f"{r} {n}" for r, n in sorted(h["broken"].items()))
        lines.append(
            f"stage-check: not healthy: {100 * h['broken_share']:.0f}% of items broken (failure "
            f"limit {100 * h['failure_limit']:.0f}%): {reasons}"
        )
    if lines:
        return 3, lines
    note = ""
    if h["full_context_withheld"]:
        fc = record["full_context"]
        note = (
            f"; note: full_context withheld by the spend cap after {fc['done']} of "
            f"{fc['rows']} rows"
        )
    sha = h["plan_sha256"][:8]
    if stage == "lme" and h["gate_verdict"] == "fail" and not h["both_clearly_best"]:
        ub = record["analysis"]["gate"]
        _, _, upper = interval(ub)
        return 4, [
            f"stage-check: healthy; BEAM skipped: raw clearly worse on {record['title']} (ub "
            f"{pp(upper)} < {pp(record['plan']['gate']['margin_pp'])} pp) and both is not "
            f"clearly best{note}"
        ]
    return 0, [f"stage-check: healthy (stage {stage}, plan {sha}){note}"]


def missing_record_line(path: Path) -> str:
    """stage-check's line for a record that is not there: in the make layout it names the
    stage that writes it, or the interrupted run to finish first."""
    folder = path.parent
    stage = MAKE_FOLDERS.get(folder.name)
    if path.name != "record.json" or stage is None:
        return f"stage-check: {path} not found; pass the record.json a finished stage wrote"
    out = shlex.quote(str(folder.parent))
    if (folder / "run.json").exists():
        return (
            f"stage-check: {path} not found; {folder} holds an interrupted {stage} run; finish "
            f"it first: {MAKE_TARGET} STAGE={stage} RESUME=1 OUT={out}"
        )
    return (
        f"stage-check: {path} not found; the {stage} stage has not run in this OUT: "
        f"{MAKE_TARGET} STAGE={stage} OUT={out}"
    )


# ---------------------------------------------------------------- decision rows

METHODOLOGY = 'docs/benchmarks/methodology.md, "Raw sessions vs extracted memory: decision rows"'
CHEAPER_UP_TO_Q = 10  # "cheaper": fewer tokens per question at every Q from 1 to this
SHIPPED_MARGIN_PP = -5.0  # how far `shipped` may fall below `both`
SLOWER_P95 = 2.0  # raw is "slower" when its p95 question time is above this × extracted's
SCALE_GAP_RESAMPLES = 10_000


@dataclass(frozen=True)
class StageRecord:
    """A finished stage's record.json and where it is: the run's files sit beside it."""

    path: Path
    data: dict[str, Any]

    @property
    def title(self) -> str:
        return str(self.data["title"])  # "LongMemEval-S", "BEAM 500K"

    @property
    def analysis(self) -> dict[str, Any]:
        analysis: dict[str, Any] = self.data["analysis"]
        return analysis


@dataclass(frozen=True)
class Evidence:
    """What `decide` reads. The BEAM records and the two op-planning results are optional:
    a row that needs a missing one is not decidable, and names the flag that supplies it."""

    lme: StageRecord
    beam_500k: StageRecord | None = None
    beam_100k: StageRecord | None = None
    # op_planning.py plan --profile plugin, without and with --with-tool conversation.search
    op_planning: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None


class Undecidable(Exception):
    """The records given cannot decide a condition; the message says why."""


# A condition reads the evidence and returns whether it holds, and its figures as printed.
Condition = Callable[[Evidence], tuple[bool, str]]


@dataclass(frozen=True)
class DecisionRule:
    name: str
    condition: str  # in plain words, as the methodology page's table states it
    changes: str  # what changes in Loom, as the table states it
    moves_default: bool  # a matched row is followed by the surface line
    conditions: tuple[Condition, ...]


@dataclass(frozen=True)
class Reading:
    matched: bool | None  # None: the records given cannot decide the row
    detail: str  # every condition's figures, the one that failed, or what is missing


@dataclass(frozen=True)
class PairedQuestion:
    question: str
    item: str  # the question's cluster: a BEAM chat holds about 20 questions
    qtype: str
    delta: float  # raw_sessions − extracted, as a fraction


def _need(record: StageRecord | None, flag: str) -> StageRecord:
    if record is None:
        raise Undecidable(f"needs {flag} <record>")
    return record


def _comparison(record: StageRecord, key: str = "gate") -> dict[str, Any]:
    """One comparison of the record's analysis. One withheld or never run is undecidable."""
    g = record.analysis.get(key)
    what = "gate" if key == "gate" else key.replace("_minus_", " − ")
    if not g:
        raise Undecidable(f"the {record.title} record has no {what} comparison")
    if g["verdict"] == "withheld":
        raise Undecidable(f"the {record.title} record's {what} was withheld: {g['reason']}")
    comparison: dict[str, Any] = g
    return comparison


def _arm(record: StageRecord, arm: str) -> dict[str, Any]:
    """An arm's figures; an arm whose proof failed enters no comparison."""
    proof = record.analysis["proofs"].get(arm)
    if proof is None:
        raise Undecidable(f"the {record.title} record has no {arm} arm")
    if not proof["passed"]:
        raise Undecidable(
            f"the {record.title} record's {arm} arm was withheld: proof_failed {proof['detail']}"
        )
    figures: dict[str, Any] = record.analysis["arms"][arm]
    return figures


def _verdict_text(record: StageRecord, g: Mapping[str, Any]) -> str:
    _, lb, ub = interval(g)
    margin = float(record.data["plan"]["gate"]["margin_pp"] or 0.0)
    return f"{record.title} [lb {pp(lb)}, ub {pp(ub)}] vs {pp(margin)} pp: {g['verdict']}"


def _gate_passes(record: StageRecord) -> tuple[bool, str]:
    g = _comparison(record)
    return g["verdict"] == "pass", _verdict_text(record, g)


def _lme_passes(ev: Evidence) -> tuple[bool, str]:
    return _gate_passes(ev.lme)


def _beam_passes(ev: Evidence) -> tuple[bool, str]:
    return _gate_passes(_need(ev.beam_500k, "--beam-500k"))


def _tokens_at(arm: Mapping[str, Any], q: int) -> float:
    """Tokens per question when one namespace's build serves `q` questions."""
    return float(arm["build_tok_ns"]) / q + float(arm["loop_tok"])


def _dollars_at(arm: Mapping[str, Any], q: int) -> float:
    return float(arm["build_usd_ns"]) / q + float(arm["query_usd_modelled"])


def _raw_cheaper(ev: Evidence) -> tuple[bool, str]:
    """Raw sessions cost fewer tokens per question at every Q ≤ 10. The difference is
    linear in 1/Q, so it holds at every Q in between when it holds at Q=1 and Q=10."""
    e, r = _arm(ev.lme, GATE_A), _arm(ev.lme, GATE_B)
    ends = (1, CHEAPER_UP_TO_Q)
    cheaper = all(_tokens_at(r, q) < _tokens_at(e, q) for q in ends)
    figures = "; ".join(
        f"tokens {_tokens_at(r, q):,.0f} vs {_tokens_at(e, q):,.0f}, modelled "
        f"{usd(_dollars_at(r, q))} vs {usd(_dollars_at(e, q))} at Q={q}"
        for q in ends
    )
    word = "cheaper" if cheaper else "not cheaper"
    return cheaper, f"raw {word} at Q ≤ {CHEAPER_UP_TO_Q} ({figures})"


def _raw_dearer_or_slower(ev: Evidence) -> tuple[bool, str]:
    cheaper, cost = _raw_cheaper(ev)
    e, r = _arm(ev.lme, GATE_A), _arm(ev.lme, GATE_B)
    if e["p95s"] is None or r["p95s"] is None:
        raise Undecidable(f"the {ev.lme.title} record has no p95 question time")
    slower = r["p95s"] > SLOWER_P95 * e["p95s"]
    word = "more" if slower else "not more"
    return (not cheaper) or slower, (
        f"{cost} | p95 {r['p95s']:.1f} s vs {e['p95s']:.1f} s ({word} than "
        f"{SLOWER_P95:.0f}× extracted)"
    )


def _shipped_keeps_value(ev: Evidence) -> tuple[bool, str]:
    _, lb, _ = interval(_comparison(ev.lme, "shipped_minus_both"))
    ok = lb >= SHIPPED_MARGIN_PP
    return ok, f"shipped − both lb {pp(lb)} {'≥' if ok else '<'} {pp(SHIPPED_MARGIN_PP)} pp"


def _both_minus(ev: Evidence, arm: str) -> tuple[bool, str]:
    _, lb, _ = interval(_comparison(ev.lme, f"both_minus_{arm}"))
    return lb > 0, f"both − {arm} lb {pp(lb)} {'>' if lb > 0 else '≤'} 0"


def _both_beats_extracted(ev: Evidence) -> tuple[bool, str]:
    return _both_minus(ev, GATE_A)


def _both_beats_raw(ev: Evidence) -> tuple[bool, str]:
    return _both_minus(ev, GATE_B)


def _raw_clearly_worse(ev: Evidence) -> tuple[bool, str]:
    g = _comparison(ev.lme)
    return g["verdict"] == "fail", _verdict_text(ev.lme, g)


def _routing_candidates(ev: Evidence) -> tuple[bool, str]:
    """Not a condition: the question types a routing rule could send to the turns."""
    try:
        wins = per_type_wins(ev.lme)
    except Undecidable as e:
        return True, f"per-type routing candidates: not read ({e})"
    found = ", ".join(f"{qtype} (lb {pp(lb)} pp)" for qtype, lb in wins) or "none"
    return True, f"per-type routing candidates (raw − extracted lb > 0): {found}"


def _beam_skipped(ev: Evidence) -> bool:
    """No BEAM record, and the lme record is one stage-check skips BEAM on: raw clearly
    worse and both not clearly best."""
    return (
        ev.beam_500k is None
        and _comparison(ev.lme)["verdict"] == "fail"
        and not ev.lme.analysis["both_clearly_best"]
    )


def _gap_widens(ev: Evidence) -> tuple[bool, str]:
    if _beam_skipped(ev):
        return False, "BEAM skipped"
    big = _need(ev.beam_500k, "--beam-500k")
    small = _need(ev.beam_100k, "--beam-100k")
    for record in (big, small):
        _comparison(record)  # a withheld gate names its reason
    g = scale_gap(big, small)
    widens = g.gap < 0 and g.ub < 0 and g.t_ub < 0
    if not widens:
        return False, (f"Δ(500K) − Δ(100K) = {pp(g.gap)} pp, ub {pp(g.ub)}, t ub {pp(g.t_ub)}")
    return True, (
        f"Δ(500K) {pp(g.delta_500k)} pp − Δ(100K) {pp(g.delta_100k)} pp = {pp(g.gap)} pp "
        f"[lb {pp(g.lb)}, ub {pp(g.ub)}] (chats resampled within each scale, "
        f"B={SCALE_GAP_RESAMPLES:,}) | Welch t({g.df}) [{pp(g.t_lb)}, {pp(g.t_ub)}] "
        f"({g.chats_500k} and {g.chats_100k} chats)"
    )


def _surface_loses(ev: Evidence) -> tuple[bool, str]:
    _, _, ub = interval(_comparison(ev.lme, "shipped_minus_both"))
    loses = ub < SHIPPED_MARGIN_PP
    return loses, f"shipped − both ub {pp(ub)} {'<' if loses else '≥'} {pp(SHIPPED_MARGIN_PP)} pp"


def _listing_beats_band(ev: Evidence) -> tuple[bool, str]:
    listing = ev.lme.analysis.get("listing")
    if not listing:
        raise Undecidable(f"the {ev.lme.title} record has no listing comparison (--listing-ab)")
    g = listing["gate"]
    if g["verdict"] == "withheld":
        raise Undecidable(f"the listing comparison was withheld: {g['reason']}")
    _, lb, _ = interval(g)
    band = float(listing["band_pp"])
    wins = lb > band
    return wins, f"{LISTED_ARM} − shipped lb {pp(lb)} {'>' if wins else '≤'} A/A band ±{band:.1f}"


def _tool_accuracy(result: Mapping[str, Any], history: bool) -> tuple[float | None, int]:
    """Mean tool accuracy over an op-planning result's scored rows of the history tasks
    (`history-…` ids) or of the existing ones, and how many tasks those rows cover."""
    rows = [r for r in result["scored"] if str(r["id"]).startswith("history-") == history]
    return mean(float(r["tool_acc"]) for r in rows), len({r["id"] for r in rows})


def _op_planning_holds(ev: Evidence) -> tuple[bool, str]:
    """Listing conversation.search costs no tool accuracy on the existing tasks; the
    history tasks are printed beside them, never decided on."""
    if ev.op_planning is None:
        raise Undecidable("needs --op-planning <result> --op-planning-listed <result>")
    plain, listed = ev.op_planning
    before, tasks = _tool_accuracy(plain, history=False)
    after, _ = _tool_accuracy(listed, history=False)
    if before is None or after is None:
        raise Undecidable("the op-planning results scored no existing task")
    history = f"{_cell(_tool_accuracy(plain, True)[0], '.3f')} → "
    history += _cell(_tool_accuracy(listed, True)[0], ".3f")
    return after >= before, (
        f"op-planning tool accuracy on {tasks} existing tasks {before:.3f} → {after:.3f} "
        f"(history tasks {history})"
    )


def _straddles(ev: Evidence) -> tuple[bool, str]:
    """The LongMemEval-S gate, or else the BEAM 500K gate, could not say."""
    g = _comparison(ev.lme)
    if g["verdict"] == "unresolved":
        return True, _verdict_text(ev.lme, g)
    if _beam_skipped(ev):
        return False, f"{_verdict_text(ev.lme, g)}; BEAM skipped"
    beam = _need(ev.beam_500k, "--beam-500k")
    b = _comparison(beam)
    texts = f"{_verdict_text(ev.lme, g)} | {_verdict_text(beam, b)}"
    return b["verdict"] == "unresolved", texts


DECISION_RULES: tuple[DecisionRule, ...] = (
    DecisionRule(
        name="Raw is as good and cheaper",
        condition=(
            "The LongMemEval-S gate passes at −3 pp and the BEAM 500K gate at −5 pp, raw "
            "sessions cost fewer tokens per question at every Q ≤ 10, and the lower bound of "
            "`shipped − both` is at or above −5 pp"
        ),
        changes=(
            "The install question defaults to recording on for the user's own namespaces. "
            "Plugin extraction narrows to standing rules and decisions and stops extracting "
            "episodic facts. The `loom_search` and `context.pack` conversation legs stay on "
            "by default; in a shared namespace they serve the caller's own sessions unless "
            "recording is on, with a one-time notice and attribution on every hit. "
            "`cost.summary` extraction spend per session tracks the effect."
        ),
        moves_default=True,
        conditions=(_lme_passes, _beam_passes, _raw_cheaper, _shipped_keeps_value),
    ),
    DecisionRule(
        name="Raw is as good but dearer or slower",
        condition=(
            "Both gates pass as above, and raw sessions cost more tokens per question at some "
            "Q ≤ 10 or their p95 question time on the tail items is more than twice extracted's"
        ),
        changes=("No default change. Session recall stays on the explicit and history-cue path."),
        moves_default=False,
        conditions=(_lme_passes, _beam_passes, _raw_dearer_or_slower),
    ),
    DecisionRule(
        name="Both clearly best",
        condition=(
            "On LongMemEval-S the lower bounds of `both − extracted` and `both − raw_sessions` "
            "are both above 0"
        ),
        changes=(
            "Keep extraction and turn hits together. The history-cue hook pass becomes an "
            "any-prompt pass when `shipped` confirms the gain. Recording is still asked only "
            "through the install question."
        ),
        moves_default=True,
        conditions=(_both_beats_extracted, _both_beats_raw),
    ),
    DecisionRule(
        name="Raw clearly worse",
        condition="The LongMemEval-S gate fails: its upper bound is below −3 pp",
        changes=(
            "Extraction stays the default. A question type where raw sessions win (lower "
            "bound above 0) becomes a routing rule: `phrase` and identifiers go to the "
            "lexical leg. Otherwise turn hits stay on the history-cue path only."
        ),
        moves_default=True,
        conditions=(_raw_clearly_worse, _routing_candidates),
    ),
    DecisionRule(
        name="Gap widens with scale",
        condition=(
            "On BEAM, Δ(500K) − Δ(100K) is below 0, and both its bootstrap upper bound (chats "
            "resampled within each scale) and its Welch t upper bound are below 0"
        ),
        changes=(
            'Extraction stays on for long-lived and shared namespaces even when "Raw is as '
            'good and cheaper" holds.'
        ),
        moves_default=False,
        conditions=(_gap_widens,),
    ),
    DecisionRule(
        name="Surface loses the value",
        condition="On LongMemEval-S the upper bound of `shipped − both` is below −5 pp",
        changes=(
            "No default change. Fix the surface first (hook gate, `answer_first`, "
            "`loom_search` description), then run only `shipped` again, without re-ingesting."
        ),
        moves_default=False,
        conditions=(_surface_loses,),
    ),
    DecisionRule(
        name="Listing wins",
        condition=(
            "The lower bound of `shipped_listed − shipped` on the listing items is above the "
            "A/A band, and op planning loses no tool accuracy on the existing tasks when "
            "`conversation.search` is listed"
        ),
        changes=(
            "List `conversation.search` in the `coding` and `core` toolsets, with its measured "
            "token cost and a raised listing ceiling. Otherwise it stays unlisted."
        ),
        moves_default=True,
        conditions=(_listing_beats_band, _op_planning_holds),
    ),
    DecisionRule(
        name="Unresolved",
        condition="The LongMemEval-S or the BEAM 500K interval straddles its margin",
        changes="No default change. Add BEAM 1M; never run the same design again.",
        moves_default=False,
        conditions=(_straddles,),
    ),
)


def decision_rules_sha256() -> str:
    """The rows a plan is decided by, with the thresholds their conditions compare against:
    a paid run refuses a plan written under others, and `decide` a record planned under
    others."""
    return sha256_text(
        canonical_json(
            {
                "rows": [[r.name, r.condition, r.changes] for r in DECISION_RULES],
                "cheaper_up_to_q": CHEAPER_UP_TO_Q,
                "shipped_margin_pp": SHIPPED_MARGIN_PP,
                "slower_p95": SLOWER_P95,
                "scale_gap_resamples": SCALE_GAP_RESAMPLES,
            }
        )
    )


def gate_deltas(record: StageRecord) -> list[PairedQuestion]:
    """raw_sessions − extracted per question, over the questions the record's gate compared
    and as it compared them: a question enters as its majority label (CORRECT = 1) or as
    its mean score over repeats. Read from the rows and items beside the record."""
    if not (record.path.parent / "rows.jsonl").exists():
        raise Undecidable(
            f"no rows.jsonl beside {record.path}; pass the record in the folder its run wrote"
        )
    plan = record.data["plan"]
    kind = plan["gate"]["kind"]
    rows = read_jsonl(record.path.parent / "rows.jsonl")
    items = read_jsonl(record.path.parent / "items.jsonl")
    item_of, broken = broken_questions(plan, items)
    a, b = outcomes(rows, GATE_A, kind), outcomes(rows, GATE_B, kind)
    compare: Callable[..., GateResult | WithheldResult] = (
        paired_score_gate if kind == "score" else paired_gate
    )
    g = compare(
        a,
        b,
        expected=list(item_of),
        clusters=item_of,
        broken_a=broken,
        broken_b=broken,
        failure_limit=float(record.data["failure_limit"]),
    )
    if isinstance(g, WithheldResult):
        raise Undecidable(f"the {record.title} record's gate was withheld: {g.reason}")
    qtype = {r["question"]: r["qtype"] for r in rows}

    def value(outcome: Sequence[Any]) -> float:
        if kind == "score":
            return mean(float(s) for s in outcome if s is not None) or 0.0
        return float(_majority_correct(outcome))

    return [PairedQuestion(q, item_of[q], qtype[q], value(b[q]) - value(a[q])) for q in g.keys]


def per_type_wins(record: StageRecord) -> list[tuple[str, float]]:
    """(question type, lower bound in pp) for each type where raw_sessions − extracted has
    its lower bound above 0, resampled by item."""
    by_type: dict[str, list[PairedQuestion]] = defaultdict(list)
    for p in gate_deltas(record):
        by_type[p.qtype].append(p)
    wins = []
    for qtype in sorted(by_type):
        paired = by_type[qtype]
        boot = paired_bootstrap([p.delta for p in paired], [p.item for p in paired])
        if boot.lb > 0:
            wins.append((qtype, 100 * boot.lb))
    return wins


@dataclass(frozen=True)
class ScaleGap:
    """Δ(500K) − Δ(100K) in pp. The two BEAM runs hold different chats, so the deltas are
    two independent samples: the bootstrap draws chats within each scale, and the Welch t
    interval over the chat means sits beside it, since few chats make the percentile
    bootstrap undercover."""

    delta_500k: float
    delta_100k: float
    gap: float
    lb: float
    ub: float
    t_lb: float
    t_ub: float
    df: int
    chats_500k: int
    chats_100k: int


def scale_gap(beam_500k: StageRecord, beam_100k: StageRecord) -> ScaleGap:
    big, small = gate_deltas(beam_500k), gate_deltas(beam_100k)
    d_big, c_big = [p.delta for p in big], [p.item for p in big]
    d_small, c_small = [p.delta for p in small], [p.item for p in small]
    means_big, means_small = cluster_means(d_big, c_big), cluster_means(d_small, c_small)
    if min(len(means_big), len(means_small)) < 2:
        raise Undecidable("a Welch t interval needs at least two chats at each scale")
    boot = two_sample_cluster_bootstrap(
        d_big, c_big, d_small, c_small, resamples=SCALE_GAP_RESAMPLES, seed=7
    )
    t_lb, t_ub = welch_t_interval(means_big, means_small)
    return ScaleGap(
        delta_500k=100 * statistics.fmean(d_big),
        delta_100k=100 * statistics.fmean(d_small),
        gap=100 * boot.mean,
        lb=100 * boot.lb,
        ub=100 * boot.ub,
        t_lb=100 * t_lb,
        t_ub=100 * t_ub,
        df=welch_df(means_big, means_small),
        chats_500k=len(means_big),
        chats_100k=len(means_small),
    )


def read_rule(rule: DecisionRule, ev: Evidence) -> Reading:
    """Matched when every condition holds; not matched at the first one that fails, with
    its figures; otherwise not decidable, naming what is missing."""
    held, missing = [], []
    for condition in rule.conditions:
        try:
            ok, text = condition(ev)
        except Undecidable as e:
            missing.append(str(e))
            continue
        if not ok:
            return Reading(False, text)
        held.append(text)
    if missing:
        return Reading(None, "; ".join(missing))
    return Reading(True, " | ".join(held))


def decide(ev: Evidence) -> list[str]:
    """The matched rows with their condition figures and what changes, then the rows the
    records cannot decide and why, then the rows that did not match."""
    matched: list[str] = []
    undecided: list[str] = []
    unmatched: list[str] = []
    for rule in DECISION_RULES:
        reading = read_rule(rule, ev)
        if reading.matched is None:
            undecided.append(f"not decidable: {rule.name} ({reading.detail})")
        elif not reading.matched:
            unmatched.append(f"not matched: {rule.name} ({reading.detail})")
        else:
            matched += [
                f"decision row: {rule.name} ({METHODOLOGY})",
                f"  condition: {reading.detail}",
                f"  what changes: {rule.changes}",
            ]
            if rule is DECISION_RULES[0]:  # whether facts or kept chunks carried extracted
                kinds = ev.lme.analysis["arms"][GATE_A]["evidence_by_kind"]
                split = ", ".join(
                    f"{kind} {pct(part, 0)}"
                    for kind, part in sorted(kinds.items(), key=lambda kv: -kv[1])
                )
                matched.append(f"  evidence by kind ({GATE_A}): {split or 'none recorded'}")
            if rule.moves_default:
                version = claude_code()["claude_code_version"]
                matched.append(f"  surface measured: Claude Code {version}; Codex not measured")
    return matched + undecided + unmatched


def slot_refusal(record: StageRecord, slot: str) -> str:
    """ "" when the record belongs in `slot` ("lme", "500K" or "100K"), else why not."""
    plan = record.data["plan"]
    beam = record.data["harness"] == "beam"
    scale = str(plan.get("scale") or "")
    if beam and scale != slot:
        return f"decide: {record.path} is a BEAM {scale} record; pass it as --beam-{scale.lower()}"
    if not beam and slot != "lme":
        return (
            f"decide: {record.path} is a {record.title} {plan['stage']} record; "
            f"--beam-{slot.lower()} takes the BEAM {slot} run's record"
        )
    if not beam and plan["stage"] != "lme":
        return (
            f"decide: {record.path} is a {record.title} {plan['stage']} record; LME_RECORD "
            "takes the lme stage's record"
        )
    return ""


def rules_refusal(record: StageRecord) -> str:
    """ "" when the record was planned under this checkout's decision rows, else why not:
    the rows cannot change once the results are known."""
    plan = record.data["plan"]
    planned = str(plan.get("decision_rules_sha256") or "none")
    current = decision_rules_sha256()
    if planned == current:
        return ""
    return (
        f"decide: {record.path} was planned under other decision rows (sha256 {planned[:12]}, "
        f"this checkout {current[:12]}); decide at the commit its plan names "
        f"({str(plan.get('git_commit') or 'none')[:12]})"
    )


def read_op_planning(path: Path, listed: bool) -> tuple[dict[str, Any], str]:
    """An op_planning.py plan result, and "" or the refusal when the file is not the run
    its flag takes: --toolset coding --profile plugin, with --with-tool conversation.search
    when `listed`."""
    run = "op_planning.py plan --toolset coding --profile plugin"
    run += f" --with-tool {LISTED_OP}" if listed else ""
    flag = "--op-planning-listed" if listed else "--op-planning"
    wrong = f"decide: {path} is not a result of {run}; {flag} takes that run's --out file"
    try:
        result = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return {}, f"{wrong} ({_error_text(e)})"
    if not isinstance(result, dict) or "scored" not in result:
        return {}, wrong
    want = [LISTED_OP] if listed else []
    if (
        result.get("toolset") != "coding"
        or result.get("profile") != "plugin"
        or list(result.get("with_tools") or []) != want
    ):
        return {}, wrong
    return result, ""


def op_planning_mismatch(plain: Mapping[str, Any], listed: Mapping[str, Any]) -> str:
    """ "" when the two op-planning results differ only in the listed tool, else why not:
    "Listing wins" compares their tool accuracy as one paired run."""
    differ = [
        f"{name} {plain.get(name)} vs {listed.get(name)}"
        for name in ("model", "max_steps", "first_turn", "code_tools")
        if plain.get(name) != listed.get(name)
    ]
    if plain.get("task_ids") != listed.get("task_ids"):
        differ.append("task_ids differ")
    if not differ:
        return ""
    return (
        "decide: --op-planning and --op-planning-listed come from different runs "
        f"({'; '.join(differ)})"
    )


# ---------------------------------------------------------------- blind export


def blind_export(
    rows: Sequence[Mapping[str, Any]],
    questions: Mapping[str, Question],
    out: Path,
    sample: int,
    seed: int,
) -> int:
    """Pairs of gating-arm answers whose majority labels differ, for a person to grade
    blind: `blind_pairs.csv`, and in `blind_key.json` the arm behind each answer and the
    judge's label of that answer (repeat 0's, the answer the pair shows). Returns the
    count."""
    a, b = outcomes(rows, GATE_A), outcomes(rows, GATE_B)
    discordant = sorted(
        i for i in a if i in b and _majority_correct(a[i]) != _majority_correct(b[i])
    )
    rng = random.Random(seed)
    picked = rng.sample(discordant, min(sample, len(discordant)))
    first = [r for r in rows if r["repeat"] == 0]
    answers = {(r["question"], r["arm"]): r["answer"] for r in first}
    labels = {(r["question"], r["arm"]): r["label"] or "ERROR" for r in first}
    key: dict[str, Any] = {}
    with (out / "blind_pairs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["pair_id", "question", "gold", "answer_1", "answer_2"])
        for n, item_id in enumerate(sorted(picked)):
            order = [GATE_A, GATE_B]
            rng.shuffle(order)
            q = questions[item_id]
            pair = f"p{n + 1:03d}"
            w.writerow(
                [
                    pair,
                    q.text,
                    q.payload.get("answer", ""),
                    answers.get((item_id, order[0]), ""),
                    answers.get((item_id, order[1]), ""),
                ]
            )
            key[pair] = {
                "item": item_id,
                "answer_1": order[0],
                "answer_2": order[1],
                "judge_1": labels.get((item_id, order[0]), "ERROR"),
                "judge_2": labels.get((item_id, order[1]), "ERROR"),
            }
    (out / "blind_key.json").write_text(json.dumps(key, indent=1, sort_keys=True))
    return len(picked)


BLIND_GRADES = {"1": True, "yes": True, "y": True, "true": True}
BLIND_GRADES |= {"0": False, "no": False, "n": False, "false": False}


def blind_score(pairs: Path, key: Path, grades: Path) -> list[str]:
    """Per arm, how often the person's grade (`answer_<n>_correct`, yes/no or 1/0) agrees
    with the judge's label of the same answer. Raises ValueError on a grade for a pair
    the export does not hold, or on any other grade (a blank cell is no grade)."""
    with pairs.open(newline="", encoding="utf-8") as f:
        exported = {row["pair_id"] for row in csv.DictReader(f)}
    arms_of_pair = json.loads(key.read_text())
    agree: Counter[str] = Counter()
    graded: Counter[str] = Counter()
    with grades.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            pair = row["pair_id"]
            if pair not in exported or pair not in arms_of_pair:
                raise ValueError(f"pair {pair} is not in {pairs.name} and {key.name}")
            k = arms_of_pair[pair]
            for n in ("1", "2"):
                cell = row[f"answer_{n}_correct"]
                person = BLIND_GRADES.get(cell.strip().lower())
                if person is None:
                    raise ValueError(
                        f"pair {pair}: answer_{n}_correct {cell!r}; write yes/no or 1/0"
                    )
                arm = k[f"answer_{n}"]
                graded[arm] += 1
                agree[arm] += person == (k[f"judge_{n}"] == "CORRECT")
    return [
        f"blind-score: {arm}: the person and the judge agree on {agree[arm]} of {graded[arm]} "
        f"answers ({pct(agree[arm] / graded[arm], 0)})"
        for arm in sorted(graded)
    ]


# ---------------------------------------------------------------- heartbeat


def heartbeat_line(progress: Progress, ledger: SpendLedger, eta_s: float, now: float) -> str:
    s = ledger.summary()
    money = f"{usd(s['spent_usd'])} spent, {usd(s['reserved_usd'])} reserved of {usd(s['cap_usd'])}"
    done = f"items done {progress.items_done}/{progress.items_total}"
    if progress.sequential and progress.extracting:
        return f"{_chat_line(progress, now)} | {done} | {money}"
    if progress.ingesting:
        return (
            f"ingest: {progress.ingesting} items in flight, {progress.sessions_extracted:,}/"
            f"{progress.sessions_total:,} sessions extracted, imports "
            f"{progress.imports_per_s(now):.0f}/s | {done} | {money}"
        )
    left = 1 - progress.items_done / max(1, progress.items_total)
    return (
        f"loops: {progress.loops_inflight} in flight, {progress.loops_done:,}/"
        f"{progress.loops_total:,} done | {done} | {money} | eta {_duration(eta_s * left)}"
    )


def _chat_line(progress: Progress, now: float) -> str:
    """BEAM's ingest: the chat with the most groups left, the one the stage waits on
    longest, so hours of extraction show a count that moves."""
    e = max(progress.extracting.values(), key=lambda x: x.sessions - x.done)
    elapsed = now - e.started
    per_group = elapsed / e.done if e.done else EXTRACTION_S
    line = (
        f"ingest chat {e.number}/{progress.items_total} ({e.namespace[:12]}…): groups "
        f"{e.done:,}/{e.sessions:,}, {_duration(elapsed)} elapsed, eta "
        f"{_duration(per_group * (e.sessions - e.done))}"
    )
    others = len(progress.extracting) - 1
    return line + (f", {plural(others, 'other chat')} extracting" if others else "")


def _duration(seconds: float) -> str:
    h, m = divmod(round(seconds / 60), 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


async def heartbeat(
    progress: Progress,
    ledger: SpendLedger,
    every_s: float,
    eta_s: float,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """One line every `every_s` seconds until cancelled, so a long ingest is never silent."""
    while True:
        await sleep(every_s)
        print(heartbeat_line(progress, ledger, eta_s, clock()), flush=True)


# ---------------------------------------------------------------- run folder and resume


def out_refusal(out: Path, plan: Mapping[str, Any]) -> str:
    """A fresh paid run never writes into a folder that holds one."""
    if not (out / "run.json").exists():
        return ""
    if not (out / "record.json").exists():
        return (
            f"out: {out} holds an interrupted run; continue it with --resume {out} (make: "
            f"RESUME=1), which also erases the namespaces it left; to drop it instead, "
            f"{RUN_AGAIN_DOC}"
        )
    kept = "the plans and the other stages' folders stay where they are"
    sibling = out.parent / "beam-100k"
    if out.name == make_folder(plan) == "beam-500k" and (sibling / "record.json").exists():
        # Moving beam-500k alone would run 500K again, then stop at the finished 100K run.
        k = free_suffix(out, sibling)
        return (
            f"out: {out} holds a finished stage (record.json); to run the BEAM stage again, move "
            f"both BEAM folders aside (mv {out} {out}.{k}; mv {sibling} {sibling}.{k}); {kept}"
        )
    return (
        f"out: {out} holds a finished stage (record.json); to run this stage again, move it "
        f"aside (mv {out} {out}.{free_suffix(out)}); {kept}"
    )


def resume_refusals(args: argparse.Namespace, out: Path, commit: str) -> list[str]:
    """Everything that stops a --resume, all together."""
    if not (out / "plan.json").exists():
        return [
            f"resume: {out}/plan.json not found; resume the folder a paid run wrote (it holds "
            "run.json and spend.jsonl); if the stage never started, run it without --resume "
            "(make: without RESUME=1)"
        ]
    if not (out / "run.json").exists():
        return [
            f"resume: {out} holds a plan but no run.json, so no paid run started there; start "
            f"one with --plan {out}/plan.json"
        ]
    lines = []
    if (out / "record.json").exists():
        record = json.loads((out / "record.json").read_text())
        mv = f"mv {out} {out}.{free_suffix(out)}"
        if record.get("stage_health", {}).get("spend_cap_stop"):
            lines.append(
                f"resume: {out} already holds record.json; the spend cap stopped it, and a "
                f"resume cannot raise a cap; to run the stage again with a larger budget, move it "
                f"aside ({mv}) and start it with --max-spend-usd <dollars> (make: "
                "MAX_SPEND_USD=<dollars>); it starts from its first item"
            )
        else:
            lines.append(
                f"resume: {out} already holds record.json; the run finished, so there is nothing "
                f"to resume; to run the stage again, move it aside ({mv}) and start it without "
                "--resume (make: without RESUME=1)"
            )
        return lines
    run_json = json.loads((out / "run.json").read_text())
    plan_bytes = (out / "plan.json").read_bytes()
    if run_json["git_commit"] != commit:
        done = {i["item"] for i in read_jsonl(out / "items.jsonl")}
        left = len([i for i in json.loads(plan_bytes)["items"] if i not in done])
        lines.append(
            f"resume: {out} was planned at {run_json['git_commit'][:12]}, this checkout is "
            f"{commit[:12]}; check out {run_json['git_commit'][:12]} to resume these {left} "
            f"remaining items; to drop the run instead, {RUN_AGAIN_DOC}"
        )
    sha = hashlib.sha256(plan_bytes).hexdigest()
    if sha != run_json["plan_sha256"]:
        lines.append(
            f"resume: {out}/plan.json is not the plan this stage ran (sha256 {sha[:12]}, ran "
            f"{run_json['plan_sha256'][:12]})"
        )
    if args.max_spend_usd is not None and args.max_spend_usd > run_json["cap_usd"]:
        lines.append(
            f"resume: the cap was {usd(run_json['cap_usd'])}; a resume may lower it, not raise it"
        )
    for flag, value in (
        ("--plan", args.plan),
        ("--out", args.out_given),
        ("--spent-before", args.spent_before),
    ):
        if value:
            lines.append(
                f"resume: drop {flag}; a resume takes the plan, the folder and the seeded spend "
                f"from {out}"
            )
    if args.base_url.rstrip("/") != run_json["base_url"].rstrip("/"):
        lines.append(
            f"resume: {out} ran against {run_json['base_url']}, where its leftover namespaces "
            f"are; pass --base-url {run_json['base_url']} (make: "
            f"LOOM_BASE_URL={run_json['base_url']})"
        )
    return lines


def resume_cap(
    run_json: Mapping[str, Any], plan_high_usd: float, max_spend_usd: float | None
) -> tuple[SpendCap, bool]:
    """The cap a resume keeps (run.json's), or a lower --max-spend-usd, and whether it was
    lowered. Its line is the one the run printed when it started."""
    seeded = [(s["path"], float(s["own_usd"])) for s in run_json["spent_before"]]
    cap_usd = float(run_json["cap_usd"])
    lowered = max_spend_usd is not None and max_spend_usd < cap_usd
    given = max_spend_usd if lowered else None
    if not lowered and run_json["cap_source"] == "max_spend_usd":
        given = cap_usd
    return spend_cap(plan_high_usd, given, seeded), lowered


def seeded_spend(paths: Sequence[str]) -> tuple[list[tuple[str, float]], list[str]]:
    """(record path, its spend.own_usd) per --spent-before, and the refusals."""
    seeded, lines = [], []
    for path in paths:
        try:
            record = json.loads(Path(path).read_text())
            seeded.append((path, float(record["spend"]["own_usd"])))
        except (OSError, ValueError, KeyError, TypeError) as e:
            lines.append(f"spent-before: {path} is not a stage record ({type(e).__name__}: {e})")
    return seeded, lines


def resume_line(
    counted: Mapping[str, float], ledger: SpendLedger, items_left: int, high_left: float
) -> str:
    """What a resume counted for work the kill cut short, and what is left."""
    if counted:
        parts = []
        if CALIBRATION_KEY in counted:
            parts.append("the judge calibration")
        n_items = sum(1 for k in counted if k != CALIBRATION_KEY and not k.startswith("fc:"))
        if n_items:
            parts.append(f"{n_items} item{'s' * (n_items != 1)}")
        n_fc = sum(1 for k in counted if k.startswith("fc:"))
        if n_fc:
            parts.append(f"{n_fc} full_context row{'s' * (n_fc != 1)}")
        head = (
            f"resume: counted {usd(sum(counted.values()))} at reserved high figures for work the "
            f"interruption cut short ({', '.join(parts)}); it runs again, the items in new "
            "namespaces"
        )
    else:
        head = "resume: nothing was in flight at the interruption"
    s = ledger.summary()
    return (
        f"{head} | {usd(s['spent_usd'])} spent, {usd(s['left_usd'])} left of {usd(s['cap_usd'])} "
        f"for {items_left} items still to run (high estimate {usd(high_left)})"
    )


# ---------------------------------------------------------------- CLI glue


def arm_list(text: str) -> list[str]:
    """--agent-arms as the parser hands it on: the comma list's names."""
    return [a.strip() for a in text.split(",") if a.strip()]


def add_agent_arguments(
    p: argparse.ArgumentParser, *, stages: Sequence[str], listing_ab: bool = False
) -> None:
    """The agent answerer's flags. Plan-holding flags default to None, so a paid run
    compares only the ones its command line gives. `listing_ab` adds --listing-ab."""
    g = p.add_argument_group("agent answerer (--answerer agent)")
    g.add_argument(
        "--agent-arms",
        type=arm_list,
        default=None,
        help=f"comma list from {', '.join(ARMS)} (default: all of them)",
    )
    if listing_ab:
        g.add_argument(
            "--listing-ab",
            action=argparse.BooleanOptionalAction,
            default=None,
            help=f"also run {LISTED_ARM} (shipped with {LISTED_OP} in its listing) on "
            f"{LISTING_ITEMS} items; needs shipped in --agent-arms (default off)",
        )
    g.add_argument(
        "--model",
        default=None,
        help="the agent, the judge and every server LLM role (claude-*); --dry needs it",
    )
    g.add_argument("--stage", choices=list(stages), default=None, help="recorded in the plan")
    g.add_argument("--org", default=None, help="org of the item namespaces (--dry: dev)")
    g.add_argument(
        "--aa",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=f"run {AA_ARM} on {SAMPLE_ITEMS} items for the noise band (default on)",
    )
    g.add_argument(
        "--full-context",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="after the last item, the full-history reference row per item "
        "(default on in the lme stage)",
    )
    g.add_argument(
        "--latency-tail",
        type=int,
        default=None,
        help=f"the last N plan items run with no ingest in flight (default {DEFAULT_LATENCY_TAIL})",
    )
    g.add_argument("--dry", action="store_true", help="write and print the plan; no network")
    g.add_argument(
        "--plan-out", default="", help="where --dry writes the plan (default <out>/plan.json)"
    )
    g.add_argument("--plan", default="", help="the plan a paid run follows")
    g.add_argument("--resume", default="", help="continue the interrupted paid run in this folder")
    g.add_argument(
        "--max-spend-usd",
        type=float,
        default=None,
        help="the spend cap (default: the plan's high estimate)",
    )
    g.add_argument(
        "--spent-before",
        action="append",
        default=[],
        help="a stage record whose spend counts against this run's cap (repeatable)",
    )
    g.add_argument(
        "--heartbeat", type=float, default=60.0, help="seconds between progress lines (0 = off)"
    )
    g.add_argument("--model-concurrency", type=int, default=16)
    g.add_argument(
        "--import-concurrency",
        type=int,
        default=8,
        help="threads of one item imported at once; a thread's turns go in order",
    )
    g.add_argument(
        "--rejudge",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="judge repeat 1 of the gating arms again for the judge flip rate",
    )
    g.add_argument(
        "--blind-sample",
        type=int,
        default=100,
        help="discordant pairs exported for blind grading (0 = none)",
    )
    g.add_argument("--transcripts", type=int, default=0, help="whole conversations kept per arm")


def agent_flag_refusals(args: argparse.Namespace, role_flags: Mapping[str, str]) -> list[str]:
    """Flag checks shared by the harnesses; `role_flags` maps a per-role flag to its value."""
    lines = []
    if args.agent_arms is not None:
        unknown = [a for a in args.agent_arms if a not in ARMS]
        if unknown:
            lines.append(
                f"--agent-arms: unknown arm {', '.join(unknown)} (choose from {', '.join(ARMS)})"
            )
        elif not {GATE_A, GATE_B} <= set(args.agent_arms):
            lines.append(f"--agent-arms must include {GATE_A} and {GATE_B}: the gate compares them")
    arms = args.agent_arms if args.agent_arms is not None else ARMS
    if getattr(args, "listing_ab", None) and "shipped" not in arms:
        lines.append(
            f"--listing-ab compares {LISTED_ARM} with shipped; add shipped to --agent-arms"
        )
    if args.model is not None and not args.model.startswith("claude"):
        lines.append(
            f"--model {args.model}: the agent loop runs on the Anthropic API; pick a claude-* model"
        )
    model = f"--model {args.model}" if args.model else "the plan's --model"
    for flag, value in role_flags.items():
        if value and value != args.model:
            lines.append(
                f"flags: {flag} {value} differs from {model}; drop it, one --model sets every role"
            )
    if args.dry:
        if args.model is None:
            lines.append("--dry needs --model: the plan pins one model for every role")
        if args.stage is None:
            lines.append("--dry needs --stage")
        for flag, value in (("--plan", args.plan), ("--resume", args.resume)):
            if value:
                lines.append(f"--dry writes a plan; drop {flag}")
    elif not args.plan and not args.resume:
        lines.append(
            "a paid run needs --plan (write one with --dry --plan-out <path>) or --resume <folder>"
        )
    return lines


def resolve_dry_args(args: argparse.Namespace, margin_pp: float | None) -> None:
    """Defaults for the flags a plan holds, when --dry writes one. `margin_pp` is the
    harness's gate margin (None: its comparison is descriptive)."""
    args.org = args.org or "dev"
    args.agent_arms = args.agent_arms or list(ARMS)
    args.repeats = DEFAULT_REPEATS if args.repeats is None else args.repeats
    args.gate_min_delta = margin_pp if args.gate_min_delta is None else args.gate_min_delta
    args.aa = True if args.aa is None else args.aa
    args.listing_ab = bool(getattr(args, "listing_ab", None))
    args.full_context = (args.stage == "lme") if args.full_context is None else args.full_context
    args.latency_tail = DEFAULT_LATENCY_TAIL if args.latency_tail is None else args.latency_tail


def dry_run(
    adapter: Adapter, items: Sequence[DatasetItem], args: argparse.Namespace, out: Path
) -> int:
    """Write the plan and its ids, print it and the paid command. No network."""
    resolve_dry_args(args, adapter.margin_pp)
    plan = build_plan(adapter, items, args)
    plan_path = Path(args.plan_out) if args.plan_out else out / "plan.json"
    ids = write_plan(plan, plan_path)
    for line in dry_lines(adapter, plan, plan_path, ids, args.base_url, out):
        print(line)
    return 0


@dataclass
class Opened:
    plan: dict[str, Any]
    plan_bytes: bytes
    out: Path
    run_json: dict[str, Any] | None  # set on a resume


def open_run(args: argparse.Namespace, commit: str) -> tuple[Opened | None, list[str]]:
    """The plan and folder of a paid run or a resume, or the refusals."""
    if args.resume:
        out = Path(args.resume)
        lines = resume_refusals(args, out, commit)
        if lines:
            return None, lines
        plan_bytes = (out / "plan.json").read_bytes()
        run_json = json.loads((out / "run.json").read_text())
        return Opened(json.loads(plan_bytes), plan_bytes, out, run_json), []
    plan_path = Path(args.plan)
    if not plan_path.exists():
        line = (
            f"plan: {plan_path} not found; write it first with --dry --plan-out {plan_path}, "
            "with the --model, --org and --stage the run should use"
        )
        if plan_path.name in {f"plan-{folder}.json" for folder in MAKE_FOLDERS}:
            line += (
                f" (make: {MAKE_TARGET} DRY=1 OUT={shlex.quote(str(plan_path.parent))}, with the "
                "MODEL and ORG the stage should use)"
            )
        return None, [line]
    plan_bytes = plan_path.read_bytes()
    plan = json.loads(plan_bytes)
    out = Path(args.out)
    refusal = out_refusal(out, plan)
    return (None, [refusal]) if refusal else (Opened(plan, plan_bytes, out, None), [])


async def run_stage(
    adapter: Adapter,
    args: argparse.Namespace,
    load_items: Callable[[Sequence[str], str], dict[str, DatasetItem]],  # (ids, org)
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """A paid run or a resume, from its plan to its report. Exit codes: 0 ran, 2 refused
    before any item write, 3 withheld (the cap stopped the calibration or a gate item,
    or the observed-model guard fired)."""
    commit = git_commit()
    opened, lines = open_run(args, commit)
    if opened is None:
        return _refuse(lines)
    plan, out = opened.plan, opened.out
    lines = check_plan(plan, given_plan_flags(args), plan_hashes(adapter, arms_of(plan)))
    seeded, seed_lines = seeded_spend(args.spent_before)
    lines += seed_lines
    items, item_lines = planned_items(plan, load_items(plan["items"], plan["org"]))
    lines += item_lines
    if lines:
        return _refuse(lines)
    lowered = False
    if opened.run_json:
        cap, lowered = resume_cap(opened.run_json, plan["max_spend_usd"], args.max_spend_usd)
    else:
        cap = spend_cap(plan["max_spend_usd"], args.max_spend_usd, seeded)
    limits = httpx.Limits(
        max_connections=args.concurrency * (args.ingest_concurrency + args.import_concurrency + 8)
    )
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    anthropic_headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    # The shipped arms send Claude Code's request headers (its beta features: tool search,
    # deferred loading, a system message after the first turn).
    shipped_headers = {**anthropic_headers, **claude_code()["request"]["headers"]}
    async with (
        httpx.AsyncClient(transport=transport, limits=limits, timeout=60.0) as loom,
        httpx.AsyncClient(
            transport=transport, timeout=300.0, headers=anthropic_headers
        ) as anthropic,
        httpx.AsyncClient(transport=transport, timeout=300.0, headers=shipped_headers) as shipped,
    ):
        run = Run(
            adapter=adapter,
            plan=plan,
            items=items,
            loom=loom,
            anthropic=anthropic,
            base_url=args.base_url.rstrip("/"),
            token=args.token,
            out=out,
            ledger=SpendLedger(cap.usd),
            cap=cap,
            concurrency=args.concurrency,
            ingest_concurrency=args.ingest_concurrency,
            import_concurrency=args.import_concurrency,
            keep_namespaces=args.keep_namespaces,
            transcripts=int(
                opened.run_json["transcripts"] if opened.run_json else args.transcripts
            ),
            rejudge=args.rejudge,
            failure_limit=args.gate_failure_limit,
            limits=plan_limits(plan),
            model_sem=asyncio.Semaphore(max(1, args.model_concurrency)),
            cap_lowered_on_resume=lowered,
        )
        run.shipped_anthropic = shipped
        run.tools = {arm: arm_tools(arm) for arm in run.arms if arm in ISOLATED_OPS}
        async with erase_on_exit(
            run.post_path, org=run.org, keep=args.keep_namespaces, scope=ERASURE_SCOPE
        ):
            return await _run_paid(run, opened, args, seeded, commit)


def planned_items(
    plan: Mapping[str, Any], loaded: Mapping[str, DatasetItem]
) -> tuple[dict[str, DatasetItem], list[str]]:
    """The plan's items, each with the plan's questions in the plan's order, and a
    refusal line when the dataset lacks a planned item or question."""
    missing = [i for i in plan["items"] if i not in loaded]
    if missing:
        return {}, [
            f"plan: {len(missing)} planned items are not in the dataset "
            f"({', '.join(missing[:3])}); pass the dataset the plan was written from"
        ]
    items, lost = {}, []
    for item_id in plan["items"]:
        item = loaded[item_id]
        by_qid = {q.qid: q for q in item.questions}
        planned = plan["questions"][item_id]
        lost += [qid for qid in planned if qid not in by_qid]
        kept = tuple(by_qid[qid] for qid in planned if qid in by_qid)
        items[item_id] = dataclasses.replace(item, questions=kept)
    if lost:
        return {}, [
            f"plan: {len(lost)} planned questions are not in the dataset "
            f"({', '.join(lost[:3])}); pass the dataset the plan was written from"
        ]
    return items, []


def _refuse(lines: Sequence[str]) -> int:
    for line in lines:
        print(line)
    return 2


async def _run_paid(
    run: Run,
    opened: Opened,
    args: argparse.Namespace,
    seeded: Sequence[tuple[str, float]],
    commit: str,
) -> int:
    lines = await preflight(run)
    if lines:
        return _refuse(lines)
    out, plan = run.out, run.plan
    command = resume_command(run.adapter, plan, run.base_url, out, run.cap)
    resuming = opened.run_json is not None
    run_json = opened.run_json or _start_folder(run, opened.plan_bytes, seeded, commit, command)
    journal_path = out / "spend.jsonl"
    # A kill before the first reserve leaves no journal: nothing was in flight.
    replay = (
        replay_journal(journal_path) if journal_path.exists() else JournalReplay(0.0, 0.0, {}, [])
    )
    done = {i["item"]: i["namespace"] for i in read_jsonl(out / "items.jsonl")}
    if resuming:
        _drop_unfinished(out, set(done))
    todo = [i for i in plan["items"] if i not in done]
    resumed = read_jsonl(out / "resumes.jsonl")
    with journal_path.open("a", encoding="utf-8") as journal:
        seeded_usd = sum(float(s["own_usd"]) for s in run_json["spent_before"])
        run.ledger = SpendLedger(run.cap.usd, seeded_usd + replay.settled_usd, journal)
        if resuming:
            # Work the kill cut short was paid for, at least in part: count it at its
            # reserved figure, once (the settle lines make a later resume skip it).
            counted = {key: reserved for key, (reserved, _) in replay.open.items()}
            for key, reserved in counted.items():
                run.ledger.settle(key, reserved, interrupted=True)
            high_left = sum(plan["item_high_usd"][i] for i in todo)
            print(resume_line(counted, run.ledger, len(todo), high_left))
            entry = {
                "at": datetime.now(UTC).isoformat(),
                "interrupted_usd": round(sum(counted.values()), 4),
                "interrupted_keys": sorted(counted),
                "items_rerun": sum(1 for k in counted if k in plan["item_high_usd"]),
                "calibration_reused": (out / "calibration.json").exists(),
            }
            append_jsonl(out / "resumes.jsonl", [entry])
            resumed.append(entry)
            finished = set(done.values())
            orphans = [ns for ns in replay.namespaces if ns not in finished]
            if orphans and not run.keep_namespaces:
                await run.erase(orphans)
        est = plan["estimate_usd"]
        print(
            f"stage {plan['stage']}: {plural(len(plan['items']), 'item')} × "
            f"{plural(len(run.arms), 'arm')} × {plural(run.repeats, 'repeat')}, estimate "
            f"{usd(est['low'])}–{usd(est['high'])}, cap {usd(run.cap.usd)}, ETA "
            f"{eta_text(plan['eta_s'])} (planned at {plan['git_commit'][:12]})"
        )
        if run.adapter.ingest_sequential:
            sizes = [len(run.items[i].write_bodies) for i in todo]
            beat = f"every {args.heartbeat:.0f} s" if args.heartbeat > 0 else "off"
            line = schedule_line(plan["stage"], run.adapter.title, sizes, run.concurrency)
            print(f"{line}; heartbeat {beat}")
        print(ingest_bound_line(server_pool_size()))
        print(run.cap.line)
        print(f"resume after an interruption: {command}", flush=True)
        code = await _execute(run, args, todo)
    return _finish(run, args, code, resumed)


def _drop_unfinished(out: Path, done: set[str]) -> None:
    """Before a resume appends to the run files: each keeps its complete lines only, and
    rows.jsonl only the rows of items that items.jsonl marks done, so an item a kill cut
    between its two appends runs again without leaving a second row set."""
    for name in ("items.jsonl", "full_context.jsonl", "resumes.jsonl"):
        path = out / name
        if path.exists():
            rewrite_jsonl(path, read_jsonl(path))
    rows = out / "rows.jsonl"
    if rows.exists():
        rewrite_jsonl(rows, [r for r in read_jsonl(rows) if r["item"] in done])


def _start_folder(
    run: Run, plan_bytes: bytes, seeded: Sequence[tuple[str, float]], commit: str, command: str
) -> dict[str, Any]:
    """A fresh run's folder, written before its first spend: the plan it checked, byte
    for byte, and the run-time values a resume needs."""
    run.out.mkdir(parents=True, exist_ok=True)
    (run.out / "plan.json").write_bytes(plan_bytes)
    run_json = {
        "schema": SCHEMA,
        "plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
        "git_commit": commit,
        "harness": run.adapter.harness,
        "stage": run.plan["stage"],
        "org": run.org,
        "base_url": run.base_url,
        "out": str(run.out),
        "plan_high_usd": run.plan["max_spend_usd"],
        "spent_before": [{"path": p, "own_usd": u} for p, u in seeded],
        "cap_usd": run.cap.usd,
        "cap_source": run.cap.source,
        "transcripts": run.transcripts,
        "started_at": run.started.isoformat(),
        "resume_command": command,
    }
    (run.out / "run.json").write_text(json.dumps(run_json, indent=1, sort_keys=True))
    return run_json


async def _execute(run: Run, args: argparse.Namespace, todo: Sequence[str]) -> int:
    """The calibration, the items, then the full-context reference. 0 or 3."""
    plan, out = run.plan, run.out
    p = run.progress
    p.items_total = len(plan["items"])
    p.items_done = p.items_total - len(todo)
    p.extractions_started = p.items_done
    p.sequential = run.adapter.ingest_sequential
    tail = set(plan["latency_tail_items"])
    if p.sequential:
        # One extraction at a time per item: start the longest first, so no long item
        # starts last and holds the stage open alone. The tail items stay last: one holds
        # its slot until every other item has ingested, so started early they could fill
        # every slot and wait on items that cannot start.
        head = sorted(
            (i for i in todo if i not in tail),
            key=lambda i: len(run.items[i].write_bodies),
            reverse=True,
        )
        todo = head + [i for i in todo if i in tail]
    p.sessions_total = sum(len(run.items[i].write_bodies) for i in todo)
    p.loops_total = sum(
        len(run.items[i].questions) * len(run.arms_for(i)) * run.repeats for i in todo
    )
    beat = None
    if args.heartbeat > 0:
        beat = asyncio.create_task(heartbeat(p, run.ledger, args.heartbeat, plan["eta_s"]))
    try:
        cal_path = out / "calibration.json"
        if plan["gate"]["kind"] == "majority" and not cal_path.exists():
            if not run.ledger.reserve(CALIBRATION_KEY, CALIBRATION_HIGH_USD):
                run.spend_cap_stop = "calibration"
                run.withheld.append(
                    run.cap.withheld_line(CALIBRATION_KEY, CALIBRATION_HIGH_USD, run.ledger.left)
                )
                return 3
            summary, cost = await run.adapter.calibrate(run.anthropic, run.model, plan["items"])
            run.ledger.settle(CALIBRATION_KEY, round(cost, 6))
            if summary:
                cal_path.write_text(json.dumps(summary, indent=1, sort_keys=True))
        run.pending_ingest = {i for i in todo if i not in tail}
        if not run.pending_ingest:
            run.other_ingest_done.set()
        item_sem = asyncio.Semaphore(max(1, run.concurrency))

        async def one(item_id: str) -> None:
            async with item_sem:
                await run_item(run, run.items[item_id])

        tasks = [asyncio.create_task(one(i)) for i in todo]
        try:
            await asyncio.gather(*tasks)
        except StageStop as stop:
            await _cancel(run, tasks)
            for key, reserved in list(run.ledger.reserved.items()):
                run.ledger.settle(key, reserved, interrupted=True)
            run.withheld += stop.lines
            return stop.code
        except BaseException:
            # No item outlives this block: the exit erasure must not race an item still
            # writing into a namespace it erases.
            await _cancel(run, tasks)
            raise
        if run.spend_cap_stop:
            return 3
        if plan["full_context"]:
            await _full_context(run, item_sem)
        return 0
    finally:
        if beat is not None:
            beat.cancel()


async def _cancel(run: Run, tasks: Sequence[asyncio.Task[None]]) -> None:
    """Cancel the item tasks and the model guard, and wait until each has ended."""
    pending = [*tasks, *([run.guard] if run.guard is not None else [])]
    for t in pending:
        t.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def _full_context(run: Run, item_sem: asyncio.Semaphore) -> None:
    """The full-history reference, after every gate item: a cap refusal here withholds
    only the rest of the reference (descriptive), never the gate."""
    path = run.out / "full_context.jsonl"
    done = {r["question_id"] for r in read_jsonl(path)}
    ids = [i for i in run.plan["items"] if i not in done]
    stopped = False

    async def one(item_id: str) -> None:
        nonlocal stopped
        async with item_sem:
            key, high = f"fc:{item_id}", float(run.plan["full_context_high_usd"][item_id])
            if stopped or not run.ledger.reserve(key, high):
                stopped = True
                return
            row, cost = await run.adapter.full_context_row(
                run.anthropic, item_id, run.model, run.model_sem
            )
            run.ledger.settle(key, round(cost, 6))
            append_jsonl(path, [{**row, "spend": {"reserved": high, "actual": round(cost, 6)}}])

    await asyncio.gather(*(one(i) for i in ids))
    if stopped:
        rows = len(run.plan["items"])
        k = len(read_jsonl(path))
        s = run.ledger.summary()
        print(
            f"full_context: withheld after {k} of {rows} rows by the spend cap "
            f"({usd(s['spent_usd'])} of {usd(s['cap_usd'])}); descriptive only, the gate is "
            "complete"
        )


def _finish(
    run: Run, args: argparse.Namespace, code: int, resumed: Sequence[Mapping[str, Any]]
) -> int:
    """Analyse what the folder holds, write the record, the report and the blind export."""
    out, plan = run.out, run.plan
    items = read_jsonl(out / "items.jsonl")
    rows = read_jsonl(out / "rows.jsonl")
    fc_rows = read_jsonl(out / "full_context.jsonl")
    cal_path = out / "calibration.json"
    calibration = json.loads(cal_path.read_text()) if cal_path.exists() else None
    analysis = analyse(
        plan,
        items,
        rows,
        fc_rows,
        calibration=calibration,
        questions_per_namespace=mean(len(qs) for qs in plan["questions"].values()) or 1,
        failure_limit=run.failure_limit,
    )
    spend = {
        **spend_breakdown(out / "spend.jsonl"),
        **run.ledger.summary(),
        "seeded_usd": run.cap.seeded_usd,
    }
    fc_withheld = plan["full_context"] and code == 0 and len(fc_rows) < len(plan["items"])
    record: dict[str, Any] = {
        "schema": SCHEMA,
        "harness": run.adapter.harness,
        "title": run.adapter.title,
        "stage": plan["stage"],
        "plan_sha256": hashlib.sha256((out / "plan.json").read_bytes()).hexdigest(),
        "plan": plan,
        "out": str(out),
        "base_url": run.base_url,
        "models_used": _snapshot_or_empty(),
        "server_health": run.server_health,
        "retention_days": run.retention_days,
        "token_claims": _claims_record(run.token),
        "cap_usd": run.cap.usd,
        "cap_source": run.cap.source,
        "cap_source_text": _cap_source_text(run.cap),
        "cap_lowered_on_resume": run.cap_lowered_on_resume,
        # The records whose spend this run's cap counted (a BEAM 100K run: the 500K one).
        "spent_before": [
            s["path"] for s in json.loads((out / "run.json").read_text())["spent_before"]
        ],
        "spend": spend,
        "resumed": list(resumed),
        "full_context": {
            "rows": len(plan["items"]) if plan["full_context"] else 0,
            "done": len(fc_rows),
            "withheld": "spend_cap" if fc_withheld else "",
        },
        "full_context_stats": _fc_stats(fc_rows, rows),
        "static_prefix_tokens": run.static_prefix,
        "calibration": calibration,
        "analysis": analysis,
        "withheld": list(run.withheld),
        "spend_cap_stop": run.spend_cap_stop,
        "failure_limit": run.failure_limit,
        "ingest_totals": ingest_totals(items),
        "cache_check": cache_check(rows, run.model),
        "transcripts": run.transcripts,
    }
    record["stage_health"] = stage_health(record)
    (out / "record.json").write_text(json.dumps(record, indent=1, sort_keys=True, default=str))
    text = report(record)
    (out / "report.txt").write_text(text)
    print(text, end="")
    for line in run.withheld:
        print(line)
    if args.blind_sample and plan["gate"]["kind"] == "majority":  # a person grades labels
        questions = {q.qid: q for it in run.items.values() for q in it.questions}
        blind_export(rows, questions, out, args.blind_sample, int(plan["seed"]))
    if code == 0 and analysis["gate"]["verdict"] == "withheld":
        print(f"withheld: gate ({analysis['gate']['reason']})")
        return 3
    return code


def _snapshot_or_empty() -> dict[str, str]:
    try:
        return snapshot()
    except Exception as e:  # noqa: BLE001 — the record keeps going without the snapshot
        return {"error": type(e).__name__}


def _claims_record(token: str) -> dict[str, Any]:
    claims = token_claims(token) or {}
    return {
        "consumer": claims.get("consumer", ""),
        "traffic_class": claims.get("traffic_class", ""),
        "org": claims.get("org", ""),
        "default_namespace": home_namespace(claims),
    }


def _cap_source_text(cap: SpendCap) -> str:
    if cap.source == "max_spend_usd":
        if cap.seeded_by:
            return (
                f"--max-spend-usd, one cap for the stage; {usd(cap.seeded_usd)} spent by "
                f"{cap.seeded_by} before this run"
            )
        return "--max-spend-usd"
    if cap.source == "plan_high_plus_seeded":
        return (
            f"plan high estimate + {usd(cap.seeded_usd)} spent by {cap.seeded_by} before this run"
        )
    return "plan high estimate"


def _fc_stats(
    fc_rows: Sequence[Mapping[str, Any]], rows: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    if not fc_rows:
        return {}
    abst = {r["item"] for r in rows if r["abstention"]}
    correct = [r.get("judge_label") == "CORRECT" for r in fc_rows]
    return {
        "acc": share(correct),
        "abst": share(
            r.get("judge_label") == "CORRECT" for r in fc_rows if r["question_id"] in abst
        ),
        "in_tok": mean(r["reader_prompt_tokens"] for r in fc_rows),
        "out_tok": mean(r["reader_completion_tokens"] for r in fc_rows),
    }


# ---------------------------------------------------------------- command line

# A record's top-level fields the commands below read.
RECORD_FIELDS = ("harness", "title", "plan", "analysis", "stage_health", "failure_limit")


def load_record(path: Path) -> dict[str, Any]:
    """A stage's record.json. Raises OSError, or ValueError saying what is wrong."""
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    if data.get("schema") != SCHEMA:
        raise ValueError(f"schema {data.get('schema')!r}; this checkout reads schema {SCHEMA}")
    missing = [name for name in RECORD_FIELDS if name not in data]
    if missing:
        raise ValueError(f"no {', '.join(missing)}")
    return data


def _error_text(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"


def stage_check_command(path: Path) -> int:
    """Prints whether the stage after this record may start: exit 0 healthy, 4 healthy with
    BEAM skipped, 3 not healthy, 2 for a missing or unreadable record."""
    if not path.exists():
        print(missing_record_line(path))
        return 2
    try:
        record = load_record(path)
    except (OSError, ValueError) as e:
        print(f"stage-check: {path} is not a stage record ({_error_text(e)})")
        return 2
    code, lines = stage_check(record, path.parent)
    for line in lines:
        print(line)
    return code


def decide_command(args: argparse.Namespace) -> int:
    """Checks every record against its slot, then prints the decision rows."""
    lines: list[str] = []
    records: dict[str, StageRecord] = {}
    for slot, given in (
        ("lme", args.lme_record),
        ("500K", args.beam_500k),
        ("100K", args.beam_100k),
    ):
        if not given:
            continue
        path = Path(given)
        try:
            record = StageRecord(path, load_record(path))
        except (OSError, ValueError) as e:
            lines.append(f"decide: {path} is not a stage record ({_error_text(e)})")
            continue
        refusal = slot_refusal(record, slot) or rules_refusal(record)
        if refusal:
            lines.append(refusal)
        records[slot] = record
    op_planning = None
    if bool(args.op_planning) != bool(args.op_planning_listed):
        lines.append("decide: --op-planning and --op-planning-listed go together")
    elif args.op_planning:
        plain, refusal = read_op_planning(Path(args.op_planning), listed=False)
        listed, listed_refusal = read_op_planning(Path(args.op_planning_listed), listed=True)
        mismatch = "" if refusal or listed_refusal else op_planning_mismatch(plain, listed)
        lines += [line for line in (refusal, listed_refusal, mismatch) if line]
        op_planning = (plain, listed)
    if lines:
        for line in lines:
            print(line)
        return 2
    evidence = Evidence(records["lme"], records.get("500K"), records.get("100K"), op_planning)
    for line in decide(evidence):
        print(line)
    return 0


def blind_score_command(pairs: Path, key: Path, grades: Path) -> int:
    try:
        lines = blind_score(pairs, key, grades)
    except (OSError, ValueError, KeyError) as e:
        print(f"blind-score: unreadable input ({_error_text(e)})")
        return 2
    for line in lines:
        print(line)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m bench.raw_sessions",
        description="Read the records the raw sessions vs extracted memory stages wrote.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "stage-check",
        help="whether the next stage may start: exit 0 healthy, 4 healthy with BEAM skipped "
        "(an lme record), 3 not healthy, 2 for a missing or unreadable record",
    )
    check.add_argument("record", help="the record.json a finished stage wrote")
    rows = commands.add_parser("decide", help=f"the decision rows of {METHODOLOGY}")
    rows.add_argument("lme_record", metavar="LME_RECORD", help="the lme stage's record.json")
    rows.add_argument("--beam-500k", default="", help="the BEAM 500K run's record.json")
    rows.add_argument("--beam-100k", default="", help="the BEAM 100K run's record.json")
    rows.add_argument(
        "--op-planning",
        default="",
        help="the --out file of op_planning.py plan --toolset coding --profile plugin",
    )
    rows.add_argument(
        "--op-planning-listed",
        default="",
        help=f"the same run's --out file with --with-tool {LISTED_OP}",
    )
    blind = commands.add_parser(
        "blind-score", help="how often a person's blind grades agree with the judge, per arm"
    )
    blind.add_argument("pairs", help="blind_pairs.csv")
    blind.add_argument("key", help="blind_key.json")
    blind.add_argument(
        "grades", help="CSV: pair_id, answer_1_correct, answer_2_correct (yes/no or 1/0)"
    )
    args = parser.parse_args(argv)
    if args.command == "stage-check":
        return stage_check_command(Path(args.record))
    if args.command == "decide":
        return decide_command(args)
    return blind_score_command(Path(args.pairs), Path(args.key), Path(args.grades))


__all__ = [
    "Adapter",
    "DatasetItem",
    "JudgeOut",
    "Question",
    "Thread",
    "Turn",
    "add_agent_arguments",
    "agent_flag_refusals",
    "dry_run",
    "run_stage",
    "stage_check",
    "token_claims_refusals",
]

if __name__ == "__main__":
    sys.exit(main())
