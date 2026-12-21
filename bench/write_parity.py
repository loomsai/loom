"""Write latency of the working tree against its base, per op and mode.

Build A is the base (`git merge-base HEAD origin/main`, or `--base`), build B the
working tree. Both run from source on the same ClickHouse image and settings, with the
fake providers and no background worker, on a store of 250,000 keys with ten versions
each that `bench/write_parity_store.py` builds once on build B's schema. A round is
one server process on a fresh copy of that store: 200 discarded warm-up calls, then
1,000 sequential calls and 1,000 calls at concurrency 5 of each of `memory.set`,
`memory.update`, `memory.update_by_id` and `memory.delete` on stored keys, 100
`memory.bulk_set` calls of 20 items, 300 `memory.promote` and 300 `memory.demote`
calls, 200 `knowledge.add` calls of a 20-passage document, and 200 `knowledge.restore`
calls, each on one of those documents that an unmeasured `knowledge.delete` just
deleted. One seeded generator gives every round the same calls in the same order.
Free: no provider is called.

`memory.amend` runs last in a round, as `memory.update_by_id` does (1,000 sequential
calls and 1,000 at concurrency 5 on stored keys no earlier call touched), from a
generator of its own, so the calls before it are the same with and without it. A build
is not sent an op it does not serve. An op and mode only build B answered takes no bar:
its p50 and p95 are reported, as the median over B's rounds, and no verdict.

`memory.redact` ends a round, since its mutations rewrite parts every later call would
read: 200 calls on the oldest stored version of keys no other call names, which were
never promoted, then 100 on the version the round set and promoted, once an unmeasured
`memory.update` of each of those keys has made that version history. The store needs
two versions a key. A redaction that scrubs nothing fails its round.

The whole plan runs once under each storage authority, or under the one `--authority`
names. Under the Postgres authority the run starts one Postgres container beside
ClickHouse, the store is copied into it and kept as a template database, and each
round's database is created from the template.

- Noise first: three pairs of A against A. The spread of an op and mode is
  (largest - smallest) / smallest over the six rounds. The rig is valid when it is at
  most 5% for p50 and 10% for p95; an invalid rig measures no branch and exits 1.
- The comparison: six pairs in the order A B B A A B B A A B B A. For each pair, B's
  p50 over A's p50, and the same for p95.
- The bar: the median of the six ratios. A hot path (every op but the four below) is
  inside it at 1.03 for p50 and 1.05 for p95; an administrative act
  (`memory.promote`, `memory.demote`, `memory.redact`, `knowledge.restore`) at 1.25 for
  both.
- The budget: `memory.redact` of a promoted version takes no ratio bar and no noise
  limit, since it scrubs one more table on build B than on a base without the history
  of shared copies. Each build's p50 and p95 are reported, as the median over its
  rounds, and the p99 of build B's calls, pooled over its rounds, must be inside the
  op's declared latency budget (`OP_BUDGETS_P99_MS`).
- The cross-check: the ratios of the same pairs from the server side, from the summed
  duration of each request's statements in `system.query_log`, read in microseconds.
  Where the two medians differ by more than 0.02 the op is `inconclusive` and the run
  exits 1. The server side holds the ClickHouse statements under the request's tag:
  not the ones `memory.demote` sends after it replaces its tag, and, under the
  Postgres authority, neither the inserts its publication batch sends nor any
  statement sent to Postgres: under that authority a slower commit moves the
  client-side ratio alone, and an op that is `over` there reads `inconclusive`.
- `--schema-pair` adds one pair of A on A's schema against A on B's schema, for a
  branch that adds a migration.
- `--server-env NAME=VALUE` starts the server of every round, of both builds, with
  that setting, for a branch whose difference shows only under a setting.

The output is one JSON file: for each authority every round's p50, p95 and p99, the
pair ratios, their medians, the noise spreads and each verdict (`pass`, `fail`,
`inconclusive`), and the image tags: ClickHouse's and, when that authority ran,
Postgres's. A round with a call answered by an error is discarded and ends the run
with exit 1: the file then holds the authorities that finished and, under `failed`,
the one that did not; with none finished no file is written. The run stops every
server and removes the containers, their volumes and the folders it started, each by
its exact name; without docker it exits 2 before any round.

    PYTHONPATH=$PWD .venv/bin/python bench/write_parity.py --out bench/out/write_parity.json \\
        [--base REV] [--authority clickhouse|postgres] [--schema-pair] \\
        [--noise-only] [--noise-pairs 3] \\
        [--keys 250000] [--versions-per-key 10] [--calls-divisor 1] \\
        [--server-env LOOM_<SETTING>=VALUE ...]

`tests/integration/test_write_statement_shapes.py` formats its snapshot lines with
`shape_counts` and `shape_lines` below.
"""

from __future__ import annotations

import argparse
import json
import random
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # run as a file: this checkout's modules
    sys.path.insert(0, str(ROOT))

from bench import scale_load  # noqa: E402
from bench import write_parity_store as store  # noqa: E402
from scripts.gates import mixed_version as gate  # noqa: E402
from server.core.ch_statement_text import statement_shape  # noqa: E402
from server.settings.catalog import OP_BUDGETS_P99_MS  # noqa: E402

# Settings whose value differs in every request.
MASKED_SETTINGS = frozenset({"insert_deduplication_token", "log_comment"})
# Settings that follow the ClickHouse release, so a line with them would change with it.
UNLISTED_SETTINGS = frozenset(
    {
        # Set on every connection while the oldest replica is older than 26.12
        # (server/core/ch.py); its own tests cover it.
        "use_query_condition_cache",
        # The driver's wait_end_of_query on a buffered query; only newer releases log it.
        "http_wait_end_of_query",
    }
)

STATS = ("p50", "p95")
PAIRS = 6
NOISE_PAIRS = 3
NOISE_LIMIT = {"p50": 0.05, "p95": 0.10}
HOT_PATH_BAR = {"p50": 1.03, "p95": 1.05}
ADMINISTRATIVE_BAR = {"p50": 1.25, "p95": 1.25}
ADMINISTRATIVE_ACTS = frozenset(
    {"memory.promote", "memory.demote", "memory.redact", "knowledge.restore"}
)
# A slot held to its op's declared latency budget in place of a ratio bar and a noise limit.
BUDGETED = {"memory.redact/promoted": "memory.redact"}
# The most the client-side and server-side median ratios may differ.
CROSS_CHECK = 0.02

SEED = 20
WARMUP_CALLS = 200
KEYED_OPS = ("memory.set", "memory.update", "memory.update_by_id", "memory.delete")
# Keyed ops sent after every compared slot: a build that does not serve one skips it,
# and what comes before is the same in both builds' rounds.
LAST_KEYED_OPS = ("memory.amend",)
# A past period no stored key's start reaches: the amend writes its two version rows.
AMEND_SPAN = {"valid_from": "2020-01-05T00:00:00Z", "valid_to": "2020-01-15T00:00:00Z"}
KEYED_CALLS = 1000
CONCURRENCY = 5
BULK_CALLS = 100
BULK_ITEMS = 20
PROMOTE_CALLS = 300
REDACT_CALLS = 200
REDACT_PROMOTED_CALLS = 100
# The slot that writes the promoted keys again, so the version promoted is history.
REWRITE = "rewrite"
# Slots whose calls prepare the store or a later slot: sent and not measured.
UNMEASURED = frozenset({"warmup", "knowledge.delete", REWRITE})
# The slot whose answers name the versions the round promotes.
PROMOTED_FROM = "memory.set/sequential"
DOCUMENT_CALLS = 200
PASSAGES = 20
PASSAGE_WORDS = 180
CALL_TIMEOUT_S = 120.0
# Above any rate this rig sends: a refused call fails its round.
RATE_CAP = {"capacity": 1_000_000, "rate": 1_000_000}
RATE_CLASSES = ("memory", "knowledge.add")

Round = dict[str, dict[str, Any]]


# --- statement shapes ---------------------------------------------------------------------


def shape_counts(
    statements: list[dict[str, Any]], without: frozenset[str] = frozenset()
) -> Counter[str]:
    """How many statements of a request share each line: a statement's kind, tables,
    written rows, the views it fired with their written rows, its settings by name (but
    `UNLISTED_SETTINGS`), and the shape of its text. `statements`: rows of
    `system.query_log` with `views` joined from `system.query_views_log`. A statement
    whose shape is in `without` has no line: another statement on the same tables keeps
    its own."""
    lines: Counter[str] = Counter()
    for s in statements:
        shape = statement_shape(s["query"])
        if shape in without:
            continue
        sent = ", ".join(
            f"{name}={'*' if name in MASKED_SETTINGS else value}"
            for name, value in sorted(dict(s["settings"]).items())
            if name not in UNLISTED_SETTINGS
        )
        lines[
            f"{s['query_kind']} tables=[{', '.join(sorted(s['tables']))}] "
            f"written_rows={int(s['written_rows'])} views=[{', '.join(sorted(s['views']))}] "
            f"settings=[{sent}] shape={shape}"
        ] += 1
    return lines


def shape_lines(counts: Counter[str]) -> list[str]:
    """The lines of `shape_counts`, sorted, each once with its count (`x3`) when it
    stands for more than one statement: concurrency inside a request cannot reorder them."""
    return [line if n == 1 else f"{line} x{n}" for line, n in sorted(counts.items()) if n > 0]


# --- statistics ---------------------------------------------------------------------------


def round_order(pairs: int) -> str:
    """The builds of `pairs` interleaved pairs: A B B A A B B A A B B A for six."""
    return "".join("AB" if i % 2 == 0 else "BA" for i in range(pairs))


def summary(ms: list[float]) -> dict[str, float]:
    p50, p95, p99 = (float(x) for x in np.percentile(ms, [50, 95, 99]))
    return {"p50": round(p50, 3), "p95": round(p95, 3), "p99": round(p99, 3), "n": len(ms)}


def _spread(rounds: list[Round], slot: str, stat: str) -> float:
    seen = [r[slot]["client"][stat] for r in rounds]
    return float(np.ptp(seen) / np.min(seen))


def noise(rounds: list[Round]) -> dict[str, Any]:
    """The spread of each slot over rounds of one build, and whether the rig is valid."""
    spread = {slot: {stat: _spread(rounds, slot, stat) for stat in STATS} for slot in rounds[0]}
    valid = all(
        s[stat] <= NOISE_LIMIT[stat]
        for slot, s in spread.items()
        if slot not in BUDGETED
        for stat in STATS
    )
    return {"limit": NOISE_LIMIT, "spread": spread, "valid": valid, "rounds": _figures(rounds)}


def pair_ratios(pairs: list[tuple[Round, Round]], slot: str, side: str) -> dict[str, list[float]]:
    """For each (A, B) pair, B's figure over A's, for p50 and p95; `side` is `client`
    (the call's latency) or `server` (the sum of its statements' durations)."""
    return {stat: [b[slot][side][stat] / a[slot][side][stat] for a, b in pairs] for stat in STATS}


def verdict(
    op: str, client: dict[str, list[float]], server: dict[str, list[float]]
) -> dict[str, Any]:
    """The verdict of one op and mode from its pair ratios: which bar applied, whether
    the median ratio is `inside` or `over` it for p50 and p95, and `inconclusive` when
    the server-side median disagrees with the client-side one."""
    administrative = op in ADMINISTRATIVE_ACTS
    bar = ADMINISTRATIVE_BAR if administrative else HOT_PATH_BAR
    median = {stat: float(np.median(client[stat])) for stat in STATS}
    apart = max(abs(median[stat] - float(np.median(server[stat]))) for stat in STATS)
    inside = {stat: median[stat] <= bar[stat] for stat in STATS}
    out: dict[str, Any] = {
        "bar": "administrative act" if administrative else "hot path",
        "limit": bar,
        "median": median,
        "cross_check": apart,
        "verdict": "inconclusive"
        if apart > CROSS_CHECK
        else ("pass" if all(inside.values()) else "fail"),
    }
    out.update({stat: "inside" if inside[stat] else "over" for stat in STATS})
    return out


def _pooled(order: str, rounds: list[Round], slot: str, build: str) -> list[float]:
    """The latency of every call of `slot` over the rounds of `build`, in ms."""
    return [
        ms for b, r in zip(order, rounds, strict=True) if b == build for ms in r[slot].get("ms", [])
    ]


def budgeted(order: str, rounds: list[Round], slot: str) -> dict[str, Any]:
    """A slot with no ratio bar: each build's client-side p50 and p95 in ms, as the
    median over its rounds, build B's p99 over its pooled calls, and whether that p99
    is inside the declared latency budget of the slot's op, which is a p99."""
    budget = float(OP_BUDGETS_P99_MS[BUDGETED[slot]])
    builds = {
        build: {
            stat: float(
                np.median(
                    [
                        r[slot]["client"][stat]
                        for b, r in zip(order, rounds, strict=True)
                        if b == build
                    ]
                )
            )
            for stat in STATS
        }
        for build in sorted(set(order))
    }
    p99 = summary(_pooled(order, rounds, slot, "B"))["p99"]
    return {
        "budget_ms": budget,
        "builds": builds,
        "p99_ms": p99,
        "verdict": "pass" if p99 <= budget else "fail",
    }


def _figures(rounds: list[Round]) -> list[Round]:
    """The rounds without their calls' latencies."""
    return [
        {slot: {k: v for k, v in seen.items() if k != "ms"} for slot, seen in r.items()}
        for r in rounds
    ]


def unbarred(order: str, rounds: list[Round]) -> dict[str, dict[str, float]]:
    """The slots build A did not answer (it does not serve their op): for each, the
    median over build B's rounds of its client-side p50 and p95, in ms."""
    of_b = [r for build, r in zip(order, rounds, strict=True) if build == "B"]
    of_a = [r for build, r in zip(order, rounds, strict=True) if build == "A"]
    slots = [slot for slot in (of_b[0] if of_b else {}) if not any(slot in r for r in of_a)]
    return {
        slot: {stat: float(np.median([r[slot]["client"][stat] for r in of_b])) for stat in STATS}
        for slot in slots
    }


def _compared(order: str, rounds: list[Round]) -> dict[str, Any]:
    """The pair ratios, medians and verdicts of rounds run in `order`, and each build's
    p99 over the pooled calls. A slot only build B answered is under `unbarred`."""
    sides = [
        dict(zip(order[i : i + 2], rounds[i : i + 2], strict=True)) for i in range(0, len(order), 2)
    ]
    pairs = [(pair["A"], pair["B"]) for pair in sides]
    out: dict[str, Any] = {"order": order, "rounds": _figures(rounds)}
    out["ratios"], out["verdicts"], out["pooled_p99"] = {}, {}, {}
    out["unbarred"] = unbarred(order, rounds)
    out["budgeted"] = {}
    for slot in rounds[0]:
        if not all(slot in r for r in rounds):
            continue
        if slot in BUDGETED:
            out["budgeted"][slot] = budgeted(order, rounds, slot)
            continue
        client, server = pair_ratios(pairs, slot, "client"), pair_ratios(pairs, slot, "server")
        out["ratios"][slot] = {"client": client, "server": server}
        out["verdicts"][slot] = verdict(slot.split("/")[0], client, server)
        pooled = {build: _pooled(order, rounds, slot, build) for build in "AB"}
        out["pooled_p99"][slot] = {b: summary(ms)["p99"] for b, ms in pooled.items() if ms}
    return out


def compare(
    run_round: Callable[[str, str], Round],
    *,
    pairs: int = PAIRS,
    noise_pairs: int = NOISE_PAIRS,
    noise_only: bool = False,
    schema_pair: bool = False,
) -> dict[str, Any]:
    """The whole run. `run_round(build, schema)` measures one round of build `A` or
    `B` on the store that holds build `schema`'s schema. The noise rounds come first;
    build B is measured only on a valid rig. `exit_code` is 0 when the rig is valid
    and every verdict is `pass`."""
    report: dict[str, Any] = {"noise": noise([run_round("A", "B") for _ in range(2 * noise_pairs)])}
    report["exit_code"] = 0 if report["noise"]["valid"] else 1
    if noise_only or not report["noise"]["valid"]:
        return report
    order = round_order(pairs)
    parts = {"comparison": _compared(order, [run_round(build, "B") for build in order])}
    if schema_pair:  # "B" of this pair is build A on B's schema
        parts["schema_pair"] = _compared("AB", [run_round("A", "A"), run_round("A", "B")])
    report.update(parts)
    verdicts = [
        v["verdict"]
        for part in parts.values()
        for held in (part["verdicts"], part["budgeted"])
        for v in held.values()
    ]
    report["exit_code"] = 0 if all(v == "pass" for v in verdicts) else 1
    return report


def verdict_lines(report: dict[str, Any], authority: str) -> list[str]:
    """What the run prints: the noise spread of each op and mode, then each verdict
    with the bar that applied."""
    lines = [
        f"noise {slot} {authority}: p50 spread {s['p50']:.3f} (limit {NOISE_LIMIT['p50']}), "
        f"p95 spread {s['p95']:.3f} (limit {NOISE_LIMIT['p95']})"
        for slot, s in report["noise"]["spread"].items()
    ]
    lines.append("rig " + ("valid" if report["noise"]["valid"] else "invalid: no branch measured"))
    for part in ("comparison", "schema_pair"):
        for slot, v in report.get(part, {}).get("verdicts", {}).items():
            lines.append(
                f"{part} {slot} {authority}: {v['bar']} bar "
                f"(p50 {v['limit']['p50']}, p95 {v['limit']['p95']}): "
                f"p50 {v['median']['p50']:.3f} {v['p50']}, "
                f"p95 {v['median']['p95']:.3f} {v['p95']}, "
                f"server side apart by {v['cross_check']:.3f}: {v['verdict']}"
            )
        for slot, held in report.get(part, {}).get("budgeted", {}).items():
            figures = "; ".join(
                f"build {build} p50 {ms['p50']:.3f} ms, p95 {ms['p95']:.3f} ms"
                for build, ms in held["builds"].items()
            )
            lines.append(
                f"{part} {slot} {authority}: budget {held['budget_ms']:.0f} ms, no ratio bar: "
                f"{figures}; build B p99 {held['p99_ms']:.3f} ms: {held['verdict']}"
            )
        for slot, ms in report.get(part, {}).get("unbarred", {}).items():
            lines.append(
                f"{part} {slot} {authority}: no bar (the base does not serve it): "
                f"p50 {ms['p50']:.3f} ms, p95 {ms['p95']:.3f} ms"
            )
    return lines


# --- the rig ------------------------------------------------------------------------------


class RoundFailed(RuntimeError):
    """A call of a round was answered with an error: the round is discarded."""


def plan(keys: int, divisor: int) -> list[tuple[str, int, list[dict[str, Any]]]]:
    """The calls of one round as (slot, concurrency, bodies), the same for every round:
    the keys and texts come from one seeded generator. A call's `n` is the number of
    its stored key (`request_body` makes the op's body). No measured call writes a key
    another call wrote, but the redactions that end the round do (`_redactions`), and
    the keys promoted are ones the round has set: a delete makes Loom refuse the
    deleted value, and the generated store repeats its values over keys."""
    rng = random.Random(SEED)
    keyed = max(1, KEYED_CALLS // divisor)
    promoted = min(keyed, max(1, PROMOTE_CALLS // divisor))
    warm = max(len(KEYED_OPS), WARMUP_CALLS // divisor)
    numbers = iter(rng.sample(range(keys), warm + 2 * len(KEYED_OPS) * keyed))

    def stored(op: str, n: int) -> list[dict[str, Any]]:
        return [{"op": op, "n": next(numbers), "value": scale_load._text(rng)} for _ in range(n)]

    out = [("warmup", 1, [b for op in KEYED_OPS for b in stored(op, warm // len(KEYED_OPS))])]
    for op in KEYED_OPS:
        out += [(f"{op}/sequential", 1, stored(op, keyed))]
        out += [(f"{op}/concurrent", CONCURRENCY, stored(op, keyed))]
    bulk = [
        {
            "op": "memory.bulk_set",
            "entries": [
                {
                    "memory_key": f"bulk/{c}/{i}",
                    "memory_type": "semantic",
                    "value": scale_load._text(rng),
                }
                for i in range(BULK_ITEMS)
            ],
        }
        for c in range(max(1, BULK_CALLS // divisor))
    ]
    promote = [{"op": "memory.promote", "n": call["n"]} for call in out[1][2][:promoted]]
    documents = [
        {
            "op": "knowledge.add",
            "source_uri": f"doc://write-parity/{d}",
            "content": "\n\n".join(scale_load._text(rng, PASSAGE_WORDS) for _ in range(PASSAGES)),
        }
        for d in range(max(1, DOCUMENT_CALLS // divisor))
    ]
    out += [("memory.bulk_set/sequential", 1, bulk), ("memory.promote/sequential", 1, promote)]
    out += [("memory.demote/sequential", 1, [{**b, "op": "memory.demote"} for b in promote])]
    named = [{"source_uri": d["source_uri"]} for d in documents]
    out += [
        ("knowledge.add/sequential", 1, documents),
        ("knowledge.delete", 1, [{**d, "op": "knowledge.delete"} for d in named]),
        ("knowledge.restore/sequential", 1, [{**d, "op": "knowledge.restore"} for d in named]),
    ]
    # Their own generator and keys no call above names: the plan above is unchanged.
    last = random.Random(SEED + 1)
    used = {call["n"] for _slot, _c, calls in out for call in calls if "n" in call}
    spare = iter(last.sample(sorted(set(range(keys)) - used), 2 * len(LAST_KEYED_OPS) * keyed))

    def untouched(op: str) -> list[dict[str, Any]]:
        return [{"op": op, "n": next(spare), "value": scale_load._text(last)} for _ in range(keyed)]

    for op in LAST_KEYED_OPS:
        out += [(f"{op}/sequential", 1, untouched(op))]
        out += [(f"{op}/concurrent", CONCURRENCY, untouched(op))]
    return out + _redactions(keys, divisor, out, promote)


def _redactions(
    keys: int,
    divisor: int,
    before: list[tuple[str, int, list[dict[str, Any]]]],
    promote: list[dict[str, Any]],
) -> list[tuple[str, int, list[dict[str, Any]]]]:
    """The redactions that end a round. First of stored keys no call of `before` names,
    which were never promoted: each call scrubs the key's oldest stored version. Then
    of the first of the keys `promote` promotes: an unmeasured `memory.update` of each
    makes the version the round set and promoted history, and each call scrubs that
    version and its shared copy. Their own generator: the plan before them is unchanged."""
    rng = random.Random(SEED + 2)
    used = {call["n"] for _slot, _c, calls in before for call in calls if "n" in call}
    stored = rng.sample(sorted(set(range(keys)) - used), max(1, REDACT_CALLS // divisor))
    promoted = promote[: max(1, REDACT_PROMOTED_CALLS // divisor)]
    return [
        ("memory.redact/sequential", 1, [{"op": "memory.redact", "n": n} for n in stored]),
        (
            REWRITE,
            1,
            [
                {"op": "memory.update", "n": c["n"], "value": scale_load._text(rng)}
                for c in promoted
            ],
        ),
        ("memory.redact/promoted", 1, [{"op": "memory.redact", "n": c["n"]} for c in promoted]),
    ]


def request_body(
    call: dict[str, Any], ids: dict[str, str], versions: dict[str, int] | None = None
) -> dict[str, Any]:
    """The op's request body for one planned call. `versions`: the version of each key
    a redaction scrubs."""
    scope = {"org": scale_load.SINGLE_ORG, "namespace": scale_load.SINGLE_NS}
    op = call["op"]
    if op == "knowledge.add":
        return {**scope, "source_uri": call["source_uri"], "content": call["content"]}
    if op in ("knowledge.delete", "knowledge.restore"):
        return {**scope, "source_uri": call["source_uri"]}
    ident = {**scope, "agent": "agent0"}
    if op == "memory.bulk_set":
        return {**ident, "entries": call["entries"]}
    key = f"k/{call['n']}"
    if op == "memory.redact":
        # A version is a 64-bit stamp: sent as a string, which every JSON reader keeps whole.
        version = str((versions or {})[key])
        return {"org": scope["org"], "memory_id": ids[key], "version": version}
    if op == "memory.update_by_id":
        return {**ident, "memory_id": ids[key], "value": call["value"]}
    if op == "memory.set":
        return {**ident, "memory_key": key, "memory_type": "semantic", "value": call["value"]}
    if op == "memory.update":
        return {**ident, "memory_key": key, "value": call["value"]}
    if op == "memory.amend":
        return {**ident, "memory_key": key, "value": call["value"], **AMEND_SPAN}
    return {**ident, "memory_key": key}


def stored_ids(ch: Any, steps: list[tuple[str, int, list[dict[str, Any]]]]) -> dict[str, str]:
    """The memory id of each key the plan updates by id or redacts."""
    by_id = ("memory.update_by_id", "memory.redact")
    keys = [f"k/{c['n']}" for _s, _c, calls in steps for c in calls if c["op"] in by_id]
    rows = ch.query(
        "SELECT memory_key, toString(any(memory_id)) FROM loom.memory "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_key IN {keys:Array(String)} GROUP BY memory_key",
        parameters={"org": scale_load.SINGLE_ORG, "ns": scale_load.SINGLE_NS, "keys": keys},
    ).result_rows
    return {str(key): str(memory_id) for key, memory_id in rows}


def stored_versions(ch: Any, steps: list[tuple[str, int, list[dict[str, Any]]]]) -> dict[str, int]:
    """The oldest stored version of each key the plan redacts without promoting it."""
    keys = [
        f"k/{c['n']}"
        for slot, _c, calls in steps
        if slot == "memory.redact/sequential"
        for c in calls
    ]
    rows = ch.query(
        "SELECT memory_key, min(version) FROM loom.memory_versions "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_key IN {keys:Array(String)} GROUP BY memory_key",
        parameters={"org": scale_load.SINGLE_ORG, "ns": scale_load.SINGLE_NS, "keys": keys},
    ).result_rows
    return {str(key): int(version) for key, version in rows}


def drive(
    http: httpx.Client,
    run: str,
    slot: str,
    concurrency: int,
    calls: list[dict[str, Any]],
    ids: dict[str, str],
    versions: dict[str, int] | None = None,
    answers: dict[int, dict[str, Any]] | None = None,
) -> list[float]:
    """Send one slot's calls from `concurrency` threads; each call's latency in ms.
    The request id names the run and the slot, so `system.query_log` can be read by
    them. A call answered with an error fails the round, and so does a redaction that
    scrubbed nothing: its latency is not a redaction's. `answers` takes each call's
    answer by its position, read after the call was timed."""
    label = slot.replace("/", ".")

    def one(item: tuple[int, dict[str, Any]]) -> float:
        i, call = item
        started = time.perf_counter()
        r = http.post(
            f"/v1/{call['op']}",
            json=request_body(call, ids, versions),
            headers={"X-Request-Id": f"{run}-{label}-{i}"},
        )
        elapsed = (time.perf_counter() - started) * 1000
        if r.status_code != 200:
            raise RoundFailed(f"{call['op']} answered {r.status_code}: {r.text[:300]}")
        if answers is not None:
            answers[i] = r.json()
        if call["op"] == "memory.redact" and r.json().get("redacted") is not True:
            raise RoundFailed(f"memory.redact scrubbed nothing: {r.text[:300]}")
        return elapsed

    with ThreadPoolExecutor(concurrency) as pool:
        return list(pool.map(one, enumerate(calls)))


def server_side(ch: Any, run: str) -> dict[str, dict[str, float]]:
    """p50 and p95, per slot, of the summed duration in ms of each request's statements
    in `system.query_log`. A duration is read from the row's two microsecond columns:
    `query_duration_ms` holds whole milliseconds, a step larger than the cross-check
    resolves on a request of a few statements."""
    scale_load.flush_logs(ch, log="query_log")
    rows = ch.query(
        "SELECT splitByChar('-', request)[2] AS label, quantileExact(0.5)(ms), "
        "quantileExact(0.95)(ms) FROM ("
        "SELECT splitByChar(' ', log_comment)[2] AS request, sum(dateDiff('microsecond', "
        "query_start_time_microseconds, event_time_microseconds)) / 1000 AS ms "
        "FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(splitByChar(' ', log_comment)[2], {run:String}) GROUP BY request"
        ") GROUP BY label",
        parameters={"run": f"{run}-"},
    ).result_rows
    return {str(label): {"p50": float(p50), "p95": float(p95)} for label, p50, p95 in rows}


def template(schema: str) -> str:
    """The Postgres template database that holds the store on build `schema`'s schema."""
    return f"loom_store_{schema.lower()}"


class Rig:
    """The trees of both builds, the snapshots by schema, and the one container and
    data folder a round uses. `postgres`: the run's Postgres, under that authority."""

    def __init__(
        self,
        work: Path,
        trees: dict[str, Path],
        snapshots: dict[str, Path],
        args: Any,
        postgres: store.Postgres | None = None,
    ) -> None:
        self.work, self.trees, self.snapshots = work, trees, snapshots
        self.postgres = postgres
        self.steps = plan(args.keys, args.calls_divisor)
        self.server_env = tuple(args.server_env)
        self.ids: dict[str, str] | None = None
        self.versions: dict[str, int] = {}
        self.rounds = 0

    def run_round(self, build: str, schema: str) -> Round:
        self.rounds += 1
        data = self.work / "data"
        store.restore(self.snapshots[schema], data)
        ch = store.Clickhouse(store.container_name(), data)
        server = store.BuildServer(
            f"{build.lower()}{self.rounds}", self.trees[build], ch.port, self.work / "logs"
        )
        server.server_env = self.server_env
        try:
            ch.start()
            if self.postgres is not None:
                self.postgres.restore(template(schema))
                server.pg_dsn = self.postgres.dsn
            server.start()
            print(f"round {self.rounds}: build {build} on schema {schema}", flush=True)
            return self._measure(ch.client(), server.url)
        finally:
            server.stop()
            ch.remove()
            shutil.rmtree(data, ignore_errors=True)

    def _measure(self, ch: Any, url: str) -> Round:
        scale_load.own_stores(ch)
        if self.ids is None:
            self.ids = stored_ids(ch, self.steps)
            self.versions = stored_versions(ch, self.steps)
        # The store's, and from the round's own sets the versions it promotes.
        ids, versions = dict(self.ids), dict(self.versions)
        run = "wp" + secrets.token_hex(4)
        out: Round = {}
        with httpx.Client(base_url=url, timeout=CALL_TIMEOUT_S) as http:
            for op_class in RATE_CLASSES:
                for scope in ({"namespace": scale_load.SINGLE_NS}, {"org": scale_load.SINGLE_ORG}):
                    cap = http.post(
                        "/v1/admin/ratelimit.set", json={**scope, "op_class": op_class, **RATE_CAP}
                    )
                    if cap.status_code != 200:
                        raise RoundFailed(f"admin/ratelimit.set answered {cap.status_code}")
            served = {str(op["name"]) for op in http.get("/v1/operations").json()}
            for slot, concurrency, calls in self.steps:
                if not served.issuperset(call["op"] for call in calls):
                    continue  # this build does not serve the slot's op
                answers: dict[int, dict[str, Any]] | None = {} if slot == PROMOTED_FROM else None
                ms = drive(http, run, slot, concurrency, calls, ids, versions, answers)
                for i, answer in (answers or {}).items():
                    key = f"k/{calls[i]['n']}"
                    ids[key], versions[key] = str(answer["memory_id"]), int(answer["version"])
                if slot not in UNMEASURED:
                    out[slot] = {"client": summary(ms), "ms": ms}
        seen = server_side(ch, run)
        ch.close()
        for slot, figures in out.items():
            figures["server"] = seen[slot.replace("/", ".")]
        return out


def measured(authority: str, work: Path, trees: dict[str, Path], args: Any) -> dict[str, Any]:
    """The whole plan under one storage authority: its stores built, then `compare`.
    The Postgres container and the snapshot folders are removed when it ends."""
    postgres = store.Postgres(store.postgres_name()) if authority == "postgres" else None
    snapshots: dict[str, Path] = {}
    try:
        if postgres is not None:
            postgres.start()  # inside the block: a start that times out has run the container
        for schema in ("B", "A") if args.schema_pair else ("B",):
            snapshots[schema] = work / f"snapshot-{authority}-{schema.lower()}"
            store.build(
                snapshots[schema],
                name=store.container_name(),
                tree=trees[schema],
                logs=work / "logs",
                keys=args.keys,
                versions=args.versions_per_key,
                postgres=postgres,
                template=template(schema),
            )
        print(f"storage authority {authority}", flush=True)
        return compare(
            Rig(work, trees, snapshots, args, postgres).run_round,
            noise_pairs=args.noise_pairs,
            noise_only=args.noise_only,
            schema_pair=args.schema_pair,
        )
    finally:
        if postgres is not None:
            postgres.remove()
        for snapshot in snapshots.values():
            shutil.rmtree(snapshot, ignore_errors=True)


def server_setting(text: str) -> tuple[str, str]:
    """`NAME=VALUE` of `--server-env` as a pair. Only a `LOOM_` name is taken: the
    servers start with no other variable of the run's environment changed."""
    name, eq, value = text.partition("=")
    if not eq or not name.startswith("LOOM_") or name == "LOOM_":
        raise argparse.ArgumentTypeError(f"expected LOOM_<SETTING>=VALUE, got {text!r}")
    return name, value


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", required=True, help="the JSON file of the run")
    p.add_argument("--base", default="", help="build A (default: the merge base with origin/main)")
    p.add_argument(
        "--authority", choices=store.AUTHORITIES, help="one storage authority (default: each)"
    )
    p.add_argument("--schema-pair", action="store_true")
    p.add_argument("--noise-only", action="store_true", help="the A-against-A rounds alone")
    p.add_argument("--noise-pairs", type=int, default=NOISE_PAIRS)
    p.add_argument("--keys", type=int, default=store.KEYS)
    p.add_argument("--versions-per-key", type=int, default=store.VERSIONS)
    p.add_argument("--calls-divisor", type=int, default=1, help="divide every call count by this")
    p.add_argument(
        "--server-env",
        action="append",
        default=[],
        type=server_setting,
        metavar="NAME=VALUE",
        help="a LOOM_ setting both builds' servers start with in every round; repeatable",
    )
    args = p.parse_args(argv)
    if not store.docker_reachable():
        print("write-parity cannot run: docker is not reachable")
        return 2
    base = args.base or _git("merge-base", "HEAD", "origin/main")
    work = Path(tempfile.mkdtemp(prefix="loom-write-parity-"))
    reports: dict[str, dict[str, Any]] = {}
    failed: dict[str, str] = {}
    try:
        (work / "logs").mkdir()
        trees = {"A": gate.base_tree(base, work / "a"), "B": gate.worktree_copy(work / "b")}
        for authority in (args.authority,) if args.authority else store.AUTHORITIES:
            try:
                reports[authority] = measured(authority, work, trees, args)
            except RoundFailed as e:  # the authorities measured before it keep their report
                print(f"write-parity failed under {authority}, the round is discarded: {e}")
                failed[authority] = str(e)
                break
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if not reports:
        return 1
    report: dict[str, Any] = {"authorities": reports, "image": gate.CH_IMAGE, "keys": args.keys}
    if "postgres" in reports:
        report["pg_image"] = store.PG_IMAGE
    if failed:
        report["failed"] = failed
    report["exit_code"] = max([int(bool(failed)), *(int(r["exit_code"]) for r in reports.values())])
    report.update(
        versions_per_key=args.versions_per_key,
        calls_divisor=args.calls_divisor,
        server_env=dict(args.server_env),
    )
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    for authority, seen in reports.items():
        print("\n".join(verdict_lines(seen, authority)))
    return int(report["exit_code"])


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


if __name__ == "__main__":
    sys.exit(main())
