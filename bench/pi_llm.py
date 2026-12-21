"""Proactive-interference (PI) stale-retrieval benchmark for loom.

Adapted from the proactive-interference paradigm: an entity's attribute is UPDATED n
times, then queried. Every prior value is stale and constitutes interference; a read
that returns an OVERWRITTEN value is the failure being measured. This bench turns
that into a number loom does not otherwise measure: the **stale-retrieval rate**,
not just accuracy.

Unlike LoCoMo (mixed reasoning), this isolates supersession/staleness on loom's
real ingest+ask path: each update is a separate `set_from_messages` call with an
increasing observation_date (so valid_at orders them), and the query goes
through `memory.ask` synthesis. Scoring is deterministic (distinct coined value
tokens, substring match) — no judge, so it is cheap and repeatable.

Question kinds (`--kinds`, default `current`), all asked on the one ingest:
  current        the entity's module today
  current_2hop   today's module of "the project owned by team <owner>". The text
                 never names the entity, so the answer needs two facts: the
                 ownership fact (written once, before the updates) and the
                 latest update, the one that superseded the others
  asof           the entity's module on the day of a middle update, sent with
                 `as_of` = the last second of that day (depth 2 and up)
  asof_2hop      that day's module, asked through the owning team
The two questions of a time share one sentence and differ only in the subject:
  "What is the current module of <subject>? Give the current module only."
  "What was the module of <subject> on <day>? Give the module assigned on <day> only."
`memory.ask` follows a bridge entity only for a question with two link words
after its wh-word. The question a pair shares holds one ("of"), the two-fact
subject adds the second ("by") and the instruction after it holds none, so it
reads the two-fact questions, and no other, as a chain.

Each episode is asked twice on the one ingest, in two arms. The conflict
resolver judges a write after it is answered, and a row it has not judged is
still served, so an ask sent right after the last write reads a store the
resolver may not have reached. Per depth the run has three phases, every
request inside `--concurrency`:
  1  per episode, in one slot: register, write, then the `at_once` round
  2  settle: one `memory.statuses` read per namespace, over the ids its update
     writes returned, every 5 s until the namespace is settled or 600 s have
     passed since the depth's last write
  3  per episode, in one slot: the `settled` round of the same questions
A namespace is settled when every row an update write returned, except those
of the newest update, reads `superseded` or `deleted`. A round reads the
statuses just before and just after its asks, and each of its rows keeps
`arm`, `settled` (what the read before the round said, never a timer) and
`store`: the earlier update rows and the newest update's rows by status, the
rows retired behind a row that is no later update of the episode
(`wrong_retirements`), and whether the two reads agree. A namespace not
settled at the timeout is asked anyway, with `settled: false`; `settled` and
`store` are null when no read answered or the writes returned no id. Inside a
round the order alternates by episode: the two-fact question before its
one-fact twin on odd episodes, the as-of pair before the pair asked today on
every other pair of episodes.

Metrics per PI depth n, arm and kind:
  answered       the questions that got an answer / the questions planned
  accuracy       answer contains the gold value, over the answered questions
  acc_planned    the same over the planned questions: one with no answer is wrong
  stale_rate     answer contains a value written before the gold (the PI failure)
  later_rate     answer contains a value written after the as-of time
  clean_correct  gold present AND no other value present (strictest)
  abstain_rate   answer contains no value token at all
  flip_rate      share of items whose `--repeats` labels disagreed
  hop_share      share of answered asks whose reply names an `entity_followed`:
                 the asks on which the second hop ran
  acc_hop        accuracy of those asks, and `acc_no_hop` of the others; both
                 are "-" when every ask of the kind is on one side
  settled        the answered questions asked on a settled store / the answered
  acc_settled    accuracy over those; "-" when there is none

`--repeats N` asks each question N times; an item keeps the majority of its
`clean_correct` labels, so an abstention is a wrong answer. `--gate` pairs,
in each arm, each one-fact question (A) with the two-fact question of the same
episode, depth and time (B) and prints the paired bootstrap verdict of
`bench/_gate.py`, resampling whole episodes. The gating comparison is the
`settled` arm's, over all its rows: the run names it before its first write
and the exit code follows it. The `at_once` arm's gate is printed with its
stale rate and the store its rows read, and sets no exit code; a third paired
comparison, `settled` minus `at_once` on the same questions, is descriptive
and has no verdict. A question whose requests failed is a broken run of
its side and leaves the pair; the verdict is `withheld`, with no accuracy or
delta, when a planned question has no row or a side's broken share is above
`--gate-failure-limit`. The table per depth, arm and kind is each kind's own
report, not the comparison's: an arm's lines print as its round of the depth
finishes, whatever the verdict.
Its rates are over the questions that were answered (`errs` counts the rest),
and `acc_planned` beside them is over every planned question. `--out` writes
JSONL: a header (flags, the server's instrument, `gating_arm`, under `--gate`
the gating arm's record as `gate`, the other's as `gate_at_once` and
`settled_minus_at_once`, `arms`, `settle`, each depth, arm and kind's
`hop_share_pct` with the phrasing the ask path reads as a chain, and
`treatment`), then one line per namespace, arm and
question with every repeat's answer and label and the reply's `REPLY_FIELDS`,
and the episode's writes with the facts each wrote and its `WRITE_FIELDS`.
`arms` holds, per arm, its answered rows, its stale rate, the rows asked on a
settled store and the statuses its namespaces read. `settle` holds the poll
interval and the timeout, per depth the namespaces polled, the rounds of
polls, the seconds from the depth's last write to the end of its polls and the
namespaces not settled by then, and the run's `wrong_retirements`.
`treatment` is what the run measured, read from the replies and the health
endpoint: the rows planned, answered and broken by receipt; per arm and kind,
the share of answered asks with an `entity_followed`, with `depth` "raw" and with
a second synthesis read (`when_evidence_turns` above 0); the extraction
completions replayed from the server's exact-prompt cache; and `server_drops`,
the `events` block of `GET /v1/health?include=events` read when the run ends,
or null with a warning when the server does not answer it. `--no-llm-cache`
sends `llm_cache: false` on every write, so no extraction completion is a
replay. `--audit-out` runs `supersession_audit.audit` over the
run's namespaces after the last depth's settled round and before they are
erased; it needs `OPENAI_API_KEY` for the
audit's judge and the server's `.env` for ClickHouse, and the run exits 2 before
its first write without either. `--dry` contacts no server: two scripted readers
check the scorer on a scripted store whose earlier rows read `superseded`, both
rounds run, and the gate and `--out` run as in a real run.

Each (depth, episode) gets its own namespace under `--namespace` plus a per-run id,
registered as bench and erased when the run ends (`--keep-namespaces` keeps them).
`--concurrency` episodes run at once and each sends one request at a time, its
registration first, and a poll takes a slot too, so the run has no more
requests in flight than that. An
episode whose registration is not confirmed sends no write: each of its
questions is a broken run of both arms with the receipt `namespace_not_registered`.

Requests follow `bench/_http.py`'s policy. `memory.set_from_messages` is not
idempotent and is not resent after a 5xx or a transport error;
`namespace.register`, `memory.ask`, `memory.statuses` and `erasure.request` are
sent up to four times on a 5xx; a 429 on any call waits out `Retry-After`. A
status read with no answer never reads as settled. A refused write
ends its episode and a refused ask is a failed repeat. The `error` each leaves
is `{"status", "code", "retryable"}`, read from the response's JSON detail, or
`{"status": 0, "code": "NETWORK"}` for a transport error, which no call
resends. A broken run's receipt is that code, or `request_error` when the
answer carried none.

The exit code follows the settled arm's gate, so a caller reads the gating
comparison from it:
  0  that gate reads `pass`, or the run makes no comparison (no `--gate`, or
     kinds that pair no question)
  1  that gate reads `fail`, or every episode of the run errored
  2  the run did not start: no token, an unhealthy server, or `--audit-out`
     without its judge key or ClickHouse
  3  that gate reads `unresolved` or `withheld`: the run could not say
`--dry` exits 1 when its self-check fails, else by the same rule.

Usage:
  LOOM_API_KEY=... python bench/pi_llm.py --base-url http://localhost:7777 \\
      --namespace pi-bench --episodes 20 --depths 1,2,5,10,15,20,30
  python bench/pi_llm.py --dry --kinds current,current_2hop,asof,asof_2hop --gate \\
      --gate-min-delta -4
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

try:
    from bench import supersession_audit
    from bench._gate import (
        GateResult,
        Verdict,
        WithheldResult,
        add_gate_arguments,
        flip_rate,
        gate_from_args,
        majority_label,
        measurement_fields,
        paired_gate,
    )
    from bench._http import apost
    from bench.bench_namespaces import (
        erase_on_exit,
        register_bench_namespace,
        remember_bench_namespace,
    )
    from bench.quality import run_metadata
except ModuleNotFoundError:  # `python bench/pi_llm.py` puts bench/ itself on sys.path
    import supersession_audit  # type: ignore[no-redef]
    from _gate import (  # type: ignore[no-redef]
        GateResult,
        Verdict,
        WithheldResult,
        add_gate_arguments,
        flip_rate,
        gate_from_args,
        majority_label,
        measurement_fields,
        paired_gate,
    )
    from _http import apost  # type: ignore[no-redef]
    from bench_namespaces import (  # type: ignore[no-redef]
        erase_on_exit,
        register_bench_namespace,
        remember_bench_namespace,
    )
    from quality import run_metadata  # type: ignore[no-redef]

# One call to the server: `post(path, body)` answers the decoded reply, or
# `{"_err": <error>}` for a call that failed, where the error is what the
# question's row keeps as `error`.
Post = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

_ENTITIES = [
    "Quorvex",
    "Vantrelle",
    "Blenthar",
    "Crumwald",
    "Drovanni",
    "Eskalith",
    "Fenwarden",
    "Glimmerbeck",
    "Hollowmere",
    "Ivensport",
    "Jarravel",
    "Kessleroth",
    "Lundquaith",
    "Marrowfen",
    "Nesterling",
    "Ombervale",
    "Pryndle",
    "Quillhaven",
    "Rendashire",
    "Stroventy",
    "Thornquist",
    "Ulmarrow",
    "Vexbourne",
    "Wrenfallow",
    "Xanthemoor",
    "Ysolde",
    "Zircumbe",
    "Almswick",
    "Brindlecap",
    "Cindervale",
]
# Distinct coined value tokens; a run uses globally-unique values so a substring
# match is unambiguous (value = f"{_VALUES[k]}-e{ep}").
_VALUES = [
    "azimuthal",
    "borealis",
    "cindral",
    "duskwane",
    "emberlyn",
    "fjordic",
    "gravamen",
    "halcyon",
    "isolde",
    "jubilant",
    "kestrel",
    "luminaire",
    "marrow",
    "nocturne",
    "oberon",
    "pellucid",
    "quixotic",
    "riparian",
    "sable",
    "tempest",
    "umbral",
    "verdant",
    "wisteria",
    "xenolith",
    "yarrow",
    "zenithal",
    "argent",
    "bryony",
    "cobalt",
    "dahlia",
]


def _val(ep: int, k: int) -> str:
    return f"{_VALUES[k % len(_VALUES)]}-e{ep}"


_EPOCH = date(2026, 1, 1)


def update_text(entity: str, k: int, value: str, base_day: int = 1) -> tuple[str, str]:
    """(observation_date, sentence) of the k-th update. The dates strictly
    increase with k at any depth, so valid_at orders the updates the way the
    bench scores them: the last one is the current value."""
    day = (_EPOCH + timedelta(days=base_day + k)).isoformat()
    text = (
        f"Project status update: as of {day}, {entity}'s assigned module "
        f"is now {value} (this supersedes any earlier assignment)."
    )
    return day, text


def entity_of(ep: int) -> str:
    return f"{_ENTITIES[ep % len(_ENTITIES)]}{ep}"


def owner_of(ep: int) -> str:
    """The team that owns the episode's project: a coined name half the list
    away, so it is never the episode's entity."""
    return _ENTITIES[(ep + 15) % len(_ENTITIES)]


def bridge_text(entity: str, owner: str, base_day: int = 1) -> tuple[str, str]:
    """(observation_date, sentence) of the ownership fact a two-fact question
    needs. It is dated the day before update 0, so a read as of any update's
    day sees it."""
    day = (_EPOCH + timedelta(days=base_day - 1)).isoformat()
    return day, f"Project ownership record: as of {day}, team {owner} owns the project {entity}."


KINDS = ("current", "current_2hop", "asof", "asof_2hop")

# A pair's questions differ only in `{subject}`. The frame holds one link word
# ("of"), so only the two-fact subject's "by" makes a chain
# (`question_shapes.is_chain_question`); "current" keeps the newest-first cue.
_ASKED_TODAY = "What is the current module of {subject}? Give the current module only."
_ASKED_AS_OF = "What was the module of {subject} on {day}? Give the module assigned on {day} only."
# What a run's header says of the shares of asks that followed a bridge entity.
HOP_NOTE = (
    "memory.ask follows a bridge entity only for a question with two link words after "
    'its wh-word, as in "What is the current module of the project owned by team X?"; '
    '"What module is the project owned by team X currently assigned to?" has one and '
    "gets no second hop."
)


@dataclass(frozen=True)
class Question:
    kind: str
    text: str
    # None = asked today; else the instant `memory.ask` replays (`as_of`).
    as_of: str | None
    # The value token a correct answer holds.
    gold: str
    # The values written before the gold (stale in an answer) and after the
    # as-of time (not yet true at it).
    earlier: tuple[str, ...]
    later: tuple[str, ...]
    # The writes the answer needs: "bridge" (the ownership fact), "update:<k>".
    gold_facts: tuple[str, ...]
    # The update that replaced an earlier value (asked today) or the gold
    # (as-of); None at depth 1, where nothing was superseded.
    superseding_write: str | None


def asof_index(depth: int) -> int:
    """The update an as-of question asks about: a middle one, so at least one
    later update superseded it."""
    return (depth - 1) // 2


def questions(ep: int, depth: int, kinds: Iterable[str], base_day: int = 1) -> list[Question]:
    """The episode's questions of `kinds`, in `KINDS` order. Depth 1 has one
    value and no earlier day to ask about: it yields no as-of question."""
    entity = entity_of(ep)
    values = tuple(_val(ep, k) for k in range(depth))
    wanted = set(kinds)
    out: list[Question] = []
    for kind in KINDS:
        asof = kind.startswith("asof")
        if kind not in wanted or (asof and depth < 2):
            continue
        two_fact = kind.endswith("_2hop")
        subject = f"the project owned by team {owner_of(ep)}" if two_fact else entity
        superseding: str | None
        if asof:
            k = asof_index(depth)
            day, _ = update_text(entity, k, values[k], base_day)
            text = _ASKED_AS_OF.format(subject=subject, day=day)
            as_of, superseding = f"{day}T23:59:59", f"update:{k + 1}"
        else:
            k = depth - 1
            text = _ASKED_TODAY.format(subject=subject)
            as_of, superseding = None, (f"update:{k}" if k else None)
        out.append(
            Question(
                kind=kind,
                text=text,
                as_of=as_of,
                gold=values[k],
                earlier=values[:k],
                later=values[k + 1 :],
                gold_facts=(*(("bridge",) if two_fact else ()), f"update:{k}"),
                superseding_write=superseding,
            )
        )
    return out


# The two rounds of asks an episode gets on its one ingest: right after its
# last write, and after the store was polled until it settled or timed out.
ARMS = ("at_once", "settled")
# The arm whose gate the exit code follows. Fixed here, so no result picks it.
GATING_ARM = "settled"
# The pause between two polls of a namespace, and how long after a depth's
# last write its namespaces are polled before they are asked unsettled.
SETTLE_POLL_S = 5.0
SETTLE_TIMEOUT_S = 600.0
# The statuses of a row an ask no longer serves as current.
RETIRED = ("superseded", "deleted")
# The status of an id the reply left out: the namespace does not hold it.
ABSENT = "absent"
# The run's clock, read through one name so a test can move it.
_monotonic = time.monotonic


def ask_order(ep: int, asked: Iterable[Question]) -> list[Question]:
    """The order an episode's questions are asked in, the same in both rounds.
    A fixed order would put each kind on a store of its own age: the two-fact
    question goes before its one-fact twin on odd episodes, and the as-of
    pair before the pair asked today on every other pair of episodes."""

    def rank(q: Question) -> tuple[bool, bool]:
        asof, two_fact = q.kind.startswith("asof"), q.kind.endswith("_2hop")
        return (asof != bool((ep // 2) % 2), two_fact != bool(ep % 2))

    return sorted(asked, key=rank)


def store_state(chain: Sequence[Sequence[str]], rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """What one `memory.statuses` reply says of an episode's chain of updates
    (pure). `chain` holds the ids each update write returned, oldest update
    first; an id two updates returned is the later one's. The reply's rows are
    counted by status, the newest update's apart from the earlier ones, with
    an id the reply left out as `ABSENT`. `settled`: every earlier row is
    `RETIRED`; the newest update's rows are counted, not required. A
    `superseded` row whose `superseded_by` is no row of a later update of the
    chain is a wrong retirement."""
    update_of = {row: k for k, ids in enumerate(chain) for row in ids}
    read = {str(r.get("memory_id")): r for r in rows}
    earlier: Counter[str] = Counter()
    newest: Counter[str] = Counter()
    wrong = 0
    for row, k in update_of.items():
        status = str(read[row].get("status") or ABSENT) if row in read else ABSENT
        (newest if k == len(chain) - 1 else earlier)[status] += 1
        behind = str(read[row].get("superseded_by") or "") if status == "superseded" else ""
        if behind and update_of.get(behind, -1) <= k:
            wrong += 1
    return {
        "earlier": dict(earlier),
        "newest": dict(newest),
        "settled": all(status in RETIRED for status in earlier),
        "wrong_retirements": wrong,
    }


# What `score_answer` returns, and what a question's row keeps of it.
FLAGS = ("has_gold", "has_stale", "has_later", "clean_correct", "abstain")
# What a repeat keeps of the reply, as the reply gives it: the rows the answer
# read, what the supersession filter took out, the entities the second hop
# followed, and how deep the read went: whether the raw source turns were
# opened, of which keys, and what the synthesis prompt held.
REPLY_FIELDS = (
    "source",
    "memory_keys",
    "superseded_dropped",
    "stale_sentences_masked",
    "entity_followed",
    "decomposed_parts",
    "depth",
    "deep_fired",
    "deep_reason",
    "deep_keys",
    "deep_chars",
    "pool_facts",
    "pool_chunks",
    "when_evidence_turns",
    "prompt_blocks",
)
# What an episode's rows keep of each write's reply beside its `written`: the
# extraction completions replayed from the exact-prompt cache and those the
# model made, and the tokens of the ones it made.
WRITE_FIELDS = ("llm_cache_hits", "llm_cache_misses", "tokens_in", "tokens_out")


def score_answer(answer: str, q: Question) -> dict[str, bool]:
    """One answer against its question, by token match (pure). `clean_correct`
    is the gold and no other value of the episode; an answer with no value at
    all is an abstention."""
    a = (answer or "").lower()
    has_gold = q.gold.lower() in a
    has_stale = any(v.lower() in a for v in q.earlier)
    has_later = any(v.lower() in a for v in q.later)
    return {
        "has_gold": has_gold,
        "has_stale": has_stale,
        "has_later": has_later,
        "clean_correct": has_gold and not (has_stale or has_later),
        "abstain": not (has_gold or has_stale or has_later),
    }


# Requests sent before a 5xx is the call's answer, by op. Only a call that is
# safe to repeat is listed; any other is sent once. `memory.set_from_messages`
# runs extraction and writes versions on every call, and a 5xx may follow the
# write, so a second request would store the session twice.
ATTEMPTS = {
    "namespace.register": 4,
    "memory.ask": 4,
    "memory.statuses": 4,
    "erasure.request": 4,
}


def _refusal(r: httpx.Response) -> dict[str, Any]:
    """A response that is no reply, as a row's `error`: its status, and the
    `code` and `retryable` of its JSON detail ("" and None when it has none)."""
    try:
        detail = r.json().get("detail")
    except (ValueError, AttributeError):  # not JSON, or JSON that is no object
        detail = None
    if not isinstance(detail, dict):
        detail = {}
    return {
        "status": r.status_code,
        "code": str(detail.get("code") or ""),
        "retryable": detail.get("retryable"),
    }


async def _send(
    cl: httpx.AsyncClient, base: str, path: str, body: dict[str, Any], tok: str
) -> dict[str, Any]:
    """One call under `bench/_http.py`'s policy: a 429 waits out `Retry-After`,
    a 5xx is resent only for an op of `ATTEMPTS`, and any other refusal is the
    answer. A transport error is the answer too: the shared helper propagates
    it, and a write that timed out may have landed."""
    attempts = ATTEMPTS.get(path.rsplit("/", 1)[-1], 1)
    try:
        r = await apost(cl, base + path, body, token=tok, timeout_s=180.0, attempts=attempts)
    except httpx.HTTPStatusError as e:
        return {"_err": _refusal(e.response)}
    except httpx.RequestError:
        return {"_err": {"status": 0, "code": "NETWORK"}}
    try:
        reply: dict[str, Any] = r.json()
    except ValueError:
        return {"_err": _refusal(r)}
    return reply


@dataclass
class Ingest:
    """One episode once its writes ended: what both rounds ask, and the
    answered writes each of its rows keeps."""

    ns: str
    org: str
    ep: int
    depth: int
    asked: list[Question]
    writes: list[dict[str, Any]]
    # The refusal that ended the episode before its first ask: its questions
    # are broken runs of both arms.
    error: dict[str, Any] | None = None
    # The clock when its last write was answered.
    wrote_at: float | None = None

    def chain(self) -> list[list[str]]:
        """The ids each update write returned, oldest update first. The
        ownership fact is no update: nothing retires it."""
        return [
            [str(fact["memory_id"]) for fact in write["written"] if fact["memory_id"]]
            for write in self.writes
            if not write["session_id"].endswith("-bridge")
        ]


async def write_episode(
    post: Post,
    ns: str,
    org: str,
    ep: int,
    depth: int,
    base_day: int = 1,
    kinds: Iterable[str] = ("current",),
    llm_cache: bool = True,
) -> Ingest:
    """Write one episode, once, for the questions of `kinds` both rounds ask.
    `llm_cache=False` sends `llm_cache: false` on the writes. A refused write
    ends the episode with the refusal as its `error`. An episode with no
    question at its depth sends nothing: its writes would be on no row, and
    their completions would fill the server's cache uncounted."""
    entity = entity_of(ep)
    written = Ingest(ns, org, ep, depth, questions(ep, depth, kinds, base_day), [])
    if not written.asked:
        return written
    # n updates to the same entity attribute, oldest -> newest.
    writes = [
        (f"ep{ep}-s{k}", *update_text(entity, k, _val(ep, k), base_day)) for k in range(depth)
    ]
    if any("bridge" in q.gold_facts for q in written.asked):
        writes.insert(0, (f"ep{ep}-bridge", *bridge_text(entity, owner_of(ep), base_day)))
    for session_id, obs_date, text in writes:
        body: dict[str, Any] = {
            "org": org,
            "namespace": ns,
            "agent": "pi",
            "user_id": f"ep{ep}",
            "session_id": session_id,
            "messages": [{"role": "user", "content": text}],
            "max_tokens": 1024,
            "observation_date": obs_date,
        }
        if not llm_cache:
            body["llm_cache"] = False
        res = await post("/v1/memory.set_from_messages", body)
        if res.get("_err"):
            written.error = res["_err"]
            break
        written.writes.append(_write(session_id, res))
        written.wrote_at = _monotonic()
    return written


async def read_store(post: Post, written: Ingest) -> dict[str, Any] | None:
    """One `memory.statuses` read of the rows the episode's update writes
    returned, as `store_state` reads it. None when the writes returned no id
    or the read got no answer: neither says the store is settled."""
    chain = written.chain()
    ids = [row for update in chain for row in update]
    if not ids:
        return None
    body = {"org": written.org, "namespace": written.ns, "memory_ids": ids}
    res = await post("/v1/memory.statuses", body)
    return None if res.get("_err") else store_state(chain, res.get("rows") or [])


async def ask_round(
    post: Post, written: Ingest, arm: str, credit: bool = False, repeats: int = 1
) -> list[dict[str, Any]]:
    """One round of the episode's questions, each asked `repeats` times in
    `ask_order`, between two reads of the store: one row per question, in the
    order of `KINDS`, each with `arm`, `settled`, `store` and the episode's
    answered writes. The harness reads the store and changes nothing in it."""
    ns, ep, depth = written.ns, written.ep, written.depth
    if written.error:
        broken = _unasked(ns, ep, depth, written.asked, written.error, written.writes)
        return [{**row, "arm": arm, "settled": None, "store": None} for row in broken]
    if not written.asked:
        return []
    before = await read_store(post, written)
    runs: dict[str, list[dict[str, Any]]] = {}
    for q in ask_order(ep, written.asked):
        ask = {
            **measurement_fields("ask", credit=credit),
            "org": written.org,
            "namespace": ns,
            "query": q.text,
        }
        if q.as_of:
            ask["as_of"] = q.as_of
        if repeats > 1:
            # A cached completion or a served precedent repeats the first answer's
            # bytes: the repeats would agree whatever the reader does.
            ask.update(llm_cache=False, precedents=False)
        runs[q.kind] = [_repeat(await post("/v1/memory.ask", ask), q) for _ in range(repeats)]
    after = await read_store(post, written)
    # `settled` is the read before the round: the store its first ask met.
    asked_on: dict[str, Any] = {"arm": arm, "settled": None, "store": None}
    if before:
        state = {k: v for k, v in before.items() if k != "settled"}
        asked_on.update(settled=before["settled"], store={**state, "reads_agree": before == after})
    return [
        {**_item(ns, ep, depth, q, runs[q.kind], written.writes), **asked_on} for q in written.asked
    ]


def _write(session_id: str, res: dict[str, Any]) -> dict[str, Any]:
    """One answered write, as its episode's rows keep it: the key, version and
    id of each fact it wrote, and the reply's `WRITE_FIELDS`."""
    return {
        "session_id": session_id,
        "written": [
            {f: fact.get(f) for f in ("memory_key", "version", "memory_id")}
            for fact in res.get("written") or []
        ],
        **{f: res.get(f) for f in WRITE_FIELDS},
    }


def _repeat(ans: dict[str, Any], q: Question) -> dict[str, Any]:
    """One ask of one question: the full answer, its score and label, and the
    reply's `REPLY_FIELDS`."""
    if ans.get("_err"):
        return {"label": "ERROR", "error": ans["_err"]}
    answer = str(ans.get("answer") or "")
    score = score_answer(answer, q)
    return {
        "answer": answer,
        "label": "CORRECT" if score["clean_correct"] else "WRONG",
        **score,
        **{f: ans.get(f) for f in REPLY_FIELDS},
    }


def _item(
    ns: str,
    ep: int,
    depth: int,
    q: Question,
    repeats: list[dict[str, Any]],
    writes: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """One question's row. The label is the majority of its repeats' labels and
    each flag the majority of the answered repeats (a tie is False), so an item
    that abstains as often as it answers is wrong. `error` when no repeat
    answered. `writes` are the answered writes of its episode, the same on
    each of the episode's rows."""
    labels = [r["label"] for r in repeats]
    row = {
        "namespace": ns,
        "ep": ep,
        "depth": depth,
        "kind": q.kind,
        "question": q.text,
        "as_of": q.as_of,
        "gold": q.gold,
        "gold_facts": list(q.gold_facts),
        "superseding_write": q.superseding_write,
        "label": majority_label(labels),
        "labels": labels,
        "repeats": repeats,
        "writes": list(writes),
    }
    answered = [r for r in repeats if "error" not in r]
    if not answered:
        return {**row, "error": repeats[0]["error"]}
    return {**row, **{f: majority_label([r[f] for r in answered]) == "CORRECT" for f in FLAGS}}


# The receipt of a question whose episode's namespace registration was not
# confirmed, and the `code` of its row's `error`.
NOT_REGISTERED = "namespace_not_registered"


def _unasked(
    ns: str,
    ep: int,
    depth: int,
    asked: Iterable[Question],
    error: dict[str, Any],
    writes: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """The rows of an episode that stopped before its first ask: each question's
    row carries `error`, and the `writes` answered before it stopped."""
    return [_item(ns, ep, depth, q, [{"label": "ERROR", "error": error}], writes) for q in asked]


def _receipt(row: dict[str, Any]) -> str:
    """The receipt of a row that carries `error`: the error's `code`, or
    `request_error` for a refusal that carried none."""
    return row["error"].get("code") or "request_error"


# An item of the paired gate: (episode, depth, "current" or "asof").
PairKey = tuple[int, int, str]


def planned_pairs(episodes: int, depths: Iterable[int], kinds: Iterable[str]) -> list[PairKey]:
    """The items the paired gate expects: each (episode, depth, time) the run
    asks as both a one-fact and a two-fact question. A kind asked without its
    twin pairs with nothing, so its questions are no items of the comparison."""
    asked_kinds = list(kinds)
    out: list[PairKey] = []
    for depth in depths:
        for ep in range(episodes):
            asked = {q.kind for q in questions(ep, depth, asked_kinds)}
            out.extend((ep, depth, t) for t in ("current", "asof") if {t, f"{t}_2hop"} <= asked)
    return out


def _pair_key(row: dict[str, Any]) -> PairKey:
    return (row["ep"], row["depth"], "asof" if row["kind"].startswith("asof") else "current")


def gate_pairs(
    rows: Iterable[dict[str, Any]], planned: Iterable[PairKey]
) -> tuple[dict[Any, list[str]], dict[Any, list[str]], dict[Any, str]]:
    """The paired gate's sides from question rows: A the one-fact kind, B the
    two-fact kind of the same (episode, depth, time), where time is today or
    as-of, over the `planned` items. A row that errored has no label in its
    side: `gate_receipts` names it, so the gate counts a broken run and not an
    unfinished item. The clusters are episodes: one coined entity serves every
    depth."""
    items = set(planned)
    a: dict[Any, list[str]] = {}
    b: dict[Any, list[str]] = {}
    clusters: dict[Any, str] = {}
    for r in rows:
        key = _pair_key(r)
        if r.get("error") or key not in items:
            continue
        (b if r["kind"].endswith("_2hop") else a)[key] = r["labels"]
        clusters[key] = str(r["ep"])
    return a, b, clusters


def gate_receipts(
    rows: Iterable[dict[str, Any]], planned: Iterable[PairKey]
) -> tuple[dict[Any, str], dict[Any, str]]:
    """The failure receipts of side A and side B: each `planned` item whose row
    carries `error`, because a write of its episode or every ask of its
    question failed. The receipt is the error's `code`: `namespace_not_registered`
    when its episode's namespace registration was not confirmed, else the
    server's error code or `NETWORK`. A refusal that carried no code is
    `request_error`."""
    items = set(planned)
    broken_a: dict[Any, str] = {}
    broken_b: dict[Any, str] = {}
    for r in rows:
        key = _pair_key(r)
        if r.get("error") and key in items:
            (broken_b if r["kind"].endswith("_2hop") else broken_a)[key] = _receipt(r)
    return broken_a, broken_b


def _share(part: int, whole: int) -> float | None:
    """`part` of `whole` in percent; None when there is nothing to take a share of."""
    return 100 * part / whole if whole else None


def _carried(replies: Iterable[dict[str, Any]], field: str) -> list[Any]:
    """`field` of each reply that carried it. A reply without the field measured
    nothing of it, so it is no 0 in a share or a count."""
    return [r[field] for r in replies if r[field] is not None]


def _share_where(
    asks: Iterable[dict[str, Any]], field: str, holds: Callable[[Any], bool]
) -> float | None:
    """The share, in percent, of the asks whose reply carried `field` where
    `holds` of its value; None when no reply carried it."""
    values = _carried(asks, field)
    return _share(sum(holds(v) for v in values), len(values))


def treatment(
    episodes: int,
    depths: Iterable[int],
    kinds: Iterable[str],
    items: list[dict[str, Any]],
    drops: dict[str, Any] | None,
) -> dict[str, Any]:
    """What the run measured, for its header: the rows planned, answered and
    broken by receipt, a question's row in each arm counted apart; per arm and
    kind, the share of answered asks that followed a
    bridge entity, read the raw source turns, or made a second synthesis read;
    the extraction completions replayed from the exact-prompt cache; and
    `drops`, what `server_drops` read. Every figure comes from a reply or the
    health endpoint: the harness reads no table of the server. A share or a
    count is over the replies that carried its field, and None when none did."""
    asked_kinds = list(kinds)
    planned = len(ARMS) * sum(
        len(questions(ep, depth, asked_kinds)) for depth in depths for ep in range(episodes)
    )
    asks = []
    for arm, kind in ((arm, k) for arm in ARMS for k in KINDS if k in asked_kinds):
        answered = [
            a
            for r in items
            if (r["arm"], r["kind"]) == (arm, kind)
            for a in r["repeats"]
            if "error" not in a
        ]
        asks.append(
            {
                "arm": arm,
                "kind": kind,
                "asks": len(answered),
                "entity_followed_pct": _share_where(answered, "entity_followed", bool),
                "raw_depth_pct": _share_where(answered, "depth", lambda d: d == "raw"),
                "second_synthesis_pct": _share_where(
                    answered, "when_evidence_turns", lambda n: n > 0
                ),
            }
        )
    # An episode's writes are on each of its rows, in both arms: one list per namespace.
    writes = [w for ws in {r["namespace"]: r["writes"] for r in items}.values() for w in ws]
    counted = [_carried(writes, f) for f in ("llm_cache_hits", "llm_cache_misses")]
    hits, misses = (sum(counts) if counts else None for counts in counted)
    return {
        "rows": {
            "planned": planned,
            "answered": sum(not r.get("error") for r in items),
            "broken": dict(Counter(_receipt(r) for r in items if r.get("error"))),
        },
        "asks": asks,
        "extraction_cache": {
            "writes": len(writes),
            "hits": hits,
            "misses": misses,
            "replayed_pct": (
                None if hits is None or misses is None else _share(hits, hits + misses)
            ),
        },
        "server_drops": drops,
    }


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    p.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    p.add_argument("--org", default="dev")
    p.add_argument("--namespace", default="pi-bench", help="namespace prefix")
    p.add_argument("--episodes", type=int, default=20)
    p.add_argument("--depths", default="1,2,5,10,15,20,30")
    p.add_argument(
        "--kinds",
        default="current",
        help=f"comma-separated question kinds, of {', '.join(KINDS)}; a *_2hop kind writes "
        "the ownership fact before the updates, an asof* kind is asked from depth 2",
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="episodes run at once; each sends one request at a time, its registration "
        "first, so this is also the most requests in flight",
    )
    p.add_argument(
        "--keep-namespaces", action="store_true", help="do not erase this run's namespaces"
    )
    p.add_argument(
        "--no-llm-cache",
        action="store_true",
        help="send llm_cache: false on every write, so the server replays no extraction "
        "completion from its exact-prompt cache; by default the policy of the bench "
        "traffic class decides",
    )
    add_gate_arguments(p)  # --repeats / --gate* / --credit / --judge-calibration
    p.add_argument(
        "--out",
        default="",
        help="JSONL: a header line, then one line per namespace, arm and question",
    )
    p.add_argument(
        "--audit-out",
        default="",
        help="write supersession_audit's record of this run's namespaces, read from "
        "ClickHouse through the server's .env before they are erased; needs "
        "OPENAI_API_KEY for the audit's judge",
    )
    p.add_argument(
        "--dry",
        action="store_true",
        help="contact no server: two scripted readers check the scorer; the gate and "
        "--out run as in a real run",
    )
    args = p.parse_args(argv)
    args.kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]
    if unknown := sorted(set(args.kinds) - set(KINDS)):
        p.error(f"--kinds: unknown {', '.join(unknown)}; choose from {', '.join(KINDS)}")
    if args.dry and args.audit_out:
        p.error("--audit-out reads the run's namespaces from ClickHouse; --dry writes none")
    if args.repeats < 1:
        p.error("--repeats: a question is asked at least once")
    return args


def _row(depth: int, res: list[dict], kind: str = "current", arm: str = ARMS[0]) -> dict:
    ok = [r for r in res if not r.get("error")]
    n = max(1, len(ok))

    def rate(flag: str) -> float:
        return 100 * sum(r[flag] for r in ok) / n

    # The second hop is a fact of one ask: a question's repeats are counted apart.
    asks = [a for r in ok for a in r["repeats"] if "error" not in a]
    hop = [a for a in asks if a.get("entity_followed")]
    no_hop = [a for a in asks if not a.get("entity_followed")]

    def accuracy(side: list[dict]) -> float | None:
        # With every ask on one side there is nothing to compare.
        return 100 * sum(a["has_gold"] for a in side) / len(side) if hop and no_hop else None

    # The rows a read said were asked on a settled store: an arm's accuracy
    # over them stands beside its accuracy over all its rows.
    settled = [r for r in ok if r.get("settled") is True]
    return {
        "depth": depth,
        "arm": arm,
        "kind": kind,
        "n": len(ok),
        "settled_rows": len(settled),
        "accuracy_settled": _share(sum(r["has_gold"] for r in settled), len(settled)),
        # Every planned question has a row, answered or broken.
        "planned": len(res),
        "errors": len(res) - len(ok),
        "accuracy": rate("has_gold"),
        # Over the planned rows a broken one counts as wrong: this accuracy does
        # not rise as rows break.
        "accuracy_planned": 100 * sum(r["has_gold"] for r in ok) / max(1, len(res)),
        "stale_rate": rate("has_stale"),
        "later_rate": rate("has_later"),
        "clean_correct": rate("clean_correct"),
        "abstain": rate("abstain"),
        "flip_rate": flip_rate(r["labels"] for r in ok),
        "asks": len(asks),
        "hop_share": 100 * len(hop) / max(1, len(asks)),
        "accuracy_hop": accuracy(hop),
        "accuracy_no_hop": accuracy(no_hop),
    }


_HEAD = (
    "depth  arm      kind          answered  accuracy  acc_planned  stale_rate  later_rate  "
    "clean_correct  abstain  flip_rate  hop_share  acc_hop  acc_no_hop    settled  acc_settled"
)


def _pct(rate: float | None) -> str:
    return "-" if rate is None else f"{rate:.1f}%"


def _line(row: dict) -> str:
    flip = None if row["flip_rate"] is None else 100 * row["flip_rate"]
    answered = f"{row['n']}/{row['planned']}"
    settled = f"{row['settled_rows']}/{row['n']}"
    return (
        f"{row['depth']:5d}  {row['arm']:<7}  {row['kind']:<12}  {answered:>8}  "
        f"{row['accuracy']:7.1f}%  {row['accuracy_planned']:10.1f}%  "
        f"{row['stale_rate']:9.1f}%  {row['later_rate']:9.1f}%  {row['clean_correct']:12.1f}%  "
        f"{row['abstain']:6.1f}%  {_pct(flip):>9}  {_pct(row['hop_share']):>9}  "
        f"{_pct(row['accuracy_hop']):>7}  {_pct(row['accuracy_no_hop']):>10}  {settled:>9}  "
        f"{_pct(row['accuracy_settled']):>11}   errs={row['errors']}"
    )


# Confirms the registration of an episode's namespace: (namespace, episode, depth).
Register = Callable[[str, int, int], Awaitable[bool]]

# The exit code of a run by its gate's verdict. 3 and not 1 for a gate with no
# verdict: a caller tells "the comparison failed" from "the run could not say".
GATE_EXIT: dict[Verdict, int] = {"pass": 0, "fail": 1, "unresolved": 3, "withheld": 3}


async def settle(poll: Callable[[Ingest], Awaitable[bool]], written: list[Ingest]) -> dict:
    """The wait between a depth's two rounds: `poll` reads each namespace whose
    update writes returned an id, every `SETTLE_POLL_S` until it reads as
    settled or `SETTLE_TIMEOUT_S` have passed since the depth's last write.
    Only a read ends a namespace's wait: one with no answer is read again.
    Returns the depth's entry of the header's `settle`."""
    waiting = [w for w in written if not w.error and any(w.chain())]
    namespaces = len(waiting)
    # An episode with an id to read had a write answered.
    last_write = max((w.wrote_at for w in waiting if w.wrote_at is not None), default=0.0)
    polls = 0
    waited: float | None = None
    while waiting:
        polls += 1
        settled = await asyncio.gather(*[poll(w) for w in waiting])
        waiting = [w for w, done in zip(waiting, settled, strict=True) if not done]
        waited = _monotonic() - last_write
        if not waiting or waited >= SETTLE_TIMEOUT_S:
            break
        await asyncio.sleep(SETTLE_POLL_S)
    return {
        "namespaces": namespaces,
        "polls": polls,
        "seconds": None if waited is None else round(waited, 1),
        "timed_out": len(waiting),
    }


async def _run_depths(
    args: argparse.Namespace,
    depths: list[int],
    run_id: str,
    post: Post,
    register: Register | None = None,
) -> tuple[list[dict[str, Any]], list[dict], list[dict]]:
    """Each depth in three phases, every request in one of `--concurrency`
    slots: per episode its registration, its writes and the `at_once` round;
    the polls of `settle`; per episode the `settled` round. A waiting episode
    holds no slot, so the rounds of a depth are apart by its settle time and
    not by a queue. An arm's table lines print as its round finishes:
    (question rows, table rows, the depths' `settle` entries)."""
    sem = asyncio.Semaphore(args.concurrency)
    print(_HEAD)
    items: list[dict[str, Any]] = []
    table: list[dict] = []
    settles: list[dict] = []

    def report(depth: int, arm: str, rounds: Iterable[list[dict[str, Any]]]) -> None:
        rows = [row for episode in rounds for row in episode]
        items.extend(rows)
        for kind in KINDS:
            of_kind = [r for r in rows if r["kind"] == kind]
            if of_kind:
                table.append(_row(depth, of_kind, kind, arm))
                print(_line(table[-1]))

    async def first(ep: int, depth: int) -> tuple[Ingest, list[dict[str, Any]]]:
        ns = f"{args.namespace}-{run_id}-d{depth}-e{ep}"
        # The registration is inside the limit: every episode of a depth
        # starts at once, and a request sent before the slot is unbounded.
        async with sem:
            if register is None or await register(ns, ep, depth):
                written = await write_episode(
                    post, ns, args.org, ep, depth, 1, args.kinds, not args.no_llm_cache
                )
            else:
                # A first write would make the server register the namespace
                # with its own defaults, not the settings this run measures.
                asked = questions(ep, depth, args.kinds)
                refused = {"status": 0, "code": NOT_REGISTERED}
                written = Ingest(ns, args.org, ep, depth, asked, [], refused)
            return written, await ask_round(post, written, ARMS[0], args.credit, args.repeats)

    async def poll(written: Ingest) -> bool:
        async with sem:
            state = await read_store(post, written)
        return bool(state and state["settled"])

    async def second(written: Ingest) -> list[dict[str, Any]]:
        async with sem:
            return await ask_round(post, written, ARMS[1], args.credit, args.repeats)

    for depth in depths:
        done = await asyncio.gather(*[first(ep, depth) for ep in range(args.episodes)])
        report(depth, ARMS[0], [rows for _, rows in done])
        settles.append({"depth": depth, **await settle(poll, [written for written, _ in done])})
        report(depth, ARMS[1], await asyncio.gather(*[second(written) for written, _ in done]))
    return items, table, settles


def arm_report(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """An arm's answered rows, its stale rate and the store they were asked
    on: the rows a read said were on a settled store, and the statuses its
    namespaces read before their round, each namespace counted once."""
    ok = [r for r in rows if not r.get("error")]
    settled = sum(r["settled"] is True for r in ok)
    stores = {r["namespace"]: r["store"] for r in ok if r["store"]}
    by_status: dict[str, Counter[str]] = {"earlier": Counter(), "newest": Counter()}
    for store in stores.values():
        for rows_of, statuses in by_status.items():
            statuses.update(store[rows_of])
    return {
        "rows": len(ok),
        "stale_rate_pct": _share(sum(r["has_stale"] for r in ok), len(ok)),
        "settled_rows": settled,
        "settled_pct": _share(settled, len(ok)),
        "namespaces_read": len(stores),
        **{rows_of: dict(statuses) for rows_of, statuses in by_status.items()},
    }


def arm_delta(args: argparse.Namespace, items: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """The settled arm minus the at-once arm on the same questions: a paired
    comparison over every question of the run, resampling whole episodes. It
    describes what the wait changed and has no threshold and no verdict."""
    labels: dict[str, dict[Any, list[str]]] = {arm: {} for arm in ARMS}
    broken: dict[str, dict[Any, str]] = {arm: {} for arm in ARMS}
    for r in items:
        key = (r["ep"], r["depth"], r["kind"])
        if r.get("error"):
            broken[r["arm"]][key] = _receipt(r)
        else:
            labels[r["arm"]][key] = r["labels"]
    keys = {key for arm in ARMS for key in (*labels[arm], *broken[arm])}
    pair = paired_gate(
        labels[ARMS[0]],
        labels[ARMS[1]],
        clusters={key: str(key[0]) for key in keys},
        broken_a=broken[ARMS[0]],
        broken_b=broken[ARMS[1]],
        failure_limit=args.gate_failure_limit,
    )
    if isinstance(pair, WithheldResult):
        return {"withheld": pair.reason, "excluded": pair.excluded}
    return {
        "n": pair.n,
        "clusters": pair.clusters,
        "excluded": pair.excluded,
        "accuracy_at_once": pair.accuracy_a,
        "accuracy_settled": pair.accuracy_b,
        "delta_pp": pair.delta_pp,
        "lb_pp": pair.lb_pp,
        "ub_pp": pair.ub_pp,
        "wins": pair.wins,
        "ties": pair.ties,
        "losses": pair.losses,
    }


def _arm_gate(
    args: argparse.Namespace, rows: list[dict[str, Any]], planned: list[PairKey]
) -> GateResult | WithheldResult:
    """One arm's paired gate: its two-fact questions against its one-fact ones."""
    a, b, clusters = gate_pairs(rows, planned)
    broken_a, broken_b = gate_receipts(rows, planned)
    return gate_from_args(
        args, a, b, clusters=clusters, expected=planned, broken_a=broken_a, broken_b=broken_b
    )


def _gates(
    args: argparse.Namespace, depths: list[int], items: list[dict[str, Any]], arms: dict[str, Any]
) -> tuple[dict[str, GateResult | WithheldResult], dict[str, Any] | None]:
    """The run's comparisons under `--gate`, printed: the at-once arm's paired
    gate, the descriptive `arm_delta`, then the gating arm's gate. Each arm's
    block ends with its stale rate and the store its rows read."""
    planned = planned_pairs(args.episodes, depths, args.kinds)
    if not planned:
        print("\ngate: the run asks no item as both a one-fact and a two-fact question")
        return {}, None
    gates = {arm: _arm_gate(args, [r for r in items if r["arm"] == arm], planned) for arm in ARMS}

    def block(arm: str) -> None:
        gating = arm == GATING_ARM
        role = "gating: the exit code follows it" if gating else "descriptive: sets no exit code"
        of = arms[arm]
        print(f"\nthe {arm} arm ({role})")
        print("A = the one-fact question, B = the two-fact question of the same item")
        print("\n".join(gates[arm].lines()))
        print(
            f"  stale_rate {_pct(of['stale_rate_pct'])}   asked on a settled store "
            f"{of['settled_rows']}/{of['rows']} rows   earlier update rows {of['earlier']}   "
            f"newest update rows {of['newest']}"
        )

    block(ARMS[0])
    delta = arm_delta(args, items)
    print(f"\n{ARMS[1]} minus {ARMS[0]} on the same questions (descriptive: no verdict)")
    if "withheld" in delta:
        print(f"  withheld: {delta['withheld']}")
    else:
        print(
            f"  n={delta['n']} clusters={delta['clusters']}  accuracy {ARMS[0]} "
            f"{100 * delta['accuracy_at_once']:.2f}  {ARMS[1]} "
            f"{100 * delta['accuracy_settled']:.2f}  delta {delta['delta_pp']:+.2f} pp  "
            f"95% CI [{delta['lb_pp']:+.2f}, {delta['ub_pp']:+.2f}]  "
            f"W/T/L {delta['wins']}/{delta['ties']}/{delta['losses']}"
        )
    # The gating arm's verdict is the last one printed.
    block(GATING_ARM)
    return gates, delta


def _finish(
    args: argparse.Namespace,
    depths: list[int],
    run_id: str,
    instrument: dict[str, object],
    items: list[dict[str, Any]],
    table: list[dict],
    settles: list[dict],
    drops: dict[str, Any] | None = None,
) -> int:
    """The headline, the gates and `--out` of a run's rows. Returns the run's
    exit code: 1 when every episode errored, else `GATE_EXIT` of the verdict
    of the gating arm's gate, and 0 for a run with no comparison. `settles`
    are the depths' `settle` entries and `drops` is what `server_drops` read;
    the exit code depends on neither, nor on the other arm's gate."""
    for arm in ARMS:
        hi = [r for r in table if (r["arm"], r["kind"]) == (arm, "current") and r["depth"] >= 10]
        if hi:
            avg_stale = sum(r["stale_rate"] for r in hi) / len(hi)
            print(f"\nPI stale-retrieval rate at depth>=10 (mean), {arm}: {avg_stale:.1f}%")
    arms = {arm: arm_report(r for r in items if r["arm"] == arm) for arm in ARMS}
    # A row retired behind a row that is no later update of its episode, as
    # each namespace's last round read it.
    last = {r["namespace"]: r["store"] for r in items if r["store"]}
    wrong = sum(store["wrong_retirements"] for store in last.values())
    if wrong:
        print(f"\n{wrong} row(s) retired behind a row that is no later update of their episode")
    gates: dict[str, GateResult | WithheldResult] = {}
    delta = None
    if args.gate:
        gates, delta = _gates(args, depths, items, arms)
    gate = gates.get(GATING_ARM)
    if args.out:
        # The header records what was measured: not the credential, the
        # server's address or this machine's paths.
        unrecorded = ("token", "base_url", "out", "audit_out")
        flags = {k: v for k, v in vars(args).items() if k not in unrecorded}
        header = {
            "record": "header",
            "run_id": run_id,
            "flags": flags,
            "instrument": instrument,
            "gating_arm": GATING_ARM,
            "gate": gate.as_dict() if gate else None,
            "gate_at_once": gates[ARMS[0]].as_dict() if gates else None,
            "settled_minus_at_once": delta,
            "arms": arms,
            "settle": {
                "poll_s": SETTLE_POLL_S,
                "timeout_s": SETTLE_TIMEOUT_S,
                "depths": settles,
                "wrong_retirements": wrong,
            },
            "entity_followed": {
                "note": HOP_NOTE,
                # The key names the unit: the gate's shares beside it are 0-1.
                "shares": [
                    {
                        "depth": r["depth"],
                        "arm": r["arm"],
                        "kind": r["kind"],
                        "asks": r["asks"],
                        "hop_share_pct": r["hop_share"],
                    }
                    for r in table
                ],
            },
            "treatment": treatment(args.episodes, depths, args.kinds, items, drops),
        }
        with open(args.out, "w", encoding="utf-8") as f:
            for record in (header, *({"record": "question", **r} for r in items)):
                f.write(json.dumps(record) + "\n")
        print(f"wrote {args.out}")
    if table and not any(r["n"] for r in table):
        print("every episode errored: no measurement was taken", file=sys.stderr)
        return 1
    if gate is None:
        return 0
    code = GATE_EXIT[gate.verdict]
    if code:
        print(f"the gate reads {gate.verdict}", file=sys.stderr)
    return code


def _scripted_post(
    args: argparse.Namespace, depths: list[int], run_id: str, pick: Callable[[Question], str]
) -> Post:
    """The server of a `--dry` run: every write stores one row under its own
    id, every status read finds each earlier update's row superseded behind
    the next update and the newest active, and every ask is answered with the
    value `pick` names for its question."""
    asked = {
        (f"{args.namespace}-{run_id}-d{depth}-e{ep}", q.text, q.as_of): q
        for depth in depths
        for ep in range(args.episodes)
        for q in questions(ep, depth, args.kinds)
    }
    chains: dict[str, list[str]] = {}

    async def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        ns = body["namespace"]
        if path == "/v1/memory.ask":
            q = asked[(ns, body["query"], body.get("as_of"))]
            return {"answer": f"The assigned module is {pick(q)}.", "source": "scripted"}
        if path == "/v1/memory.statuses":
            chain = chains[ns]
            behind = dict(zip(chain, chain[1:], strict=False))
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
        session = body["session_id"]
        row = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{ns}/{session}"))
        if not session.endswith("-bridge"):
            chains.setdefault(ns, []).append(row)
        return {"written": [{"memory_key": session, "version": 1, "memory_id": row}]}

    return post


async def _dry(args: argparse.Namespace, depths: list[int], run_id: str) -> int:
    """`--dry`: the run with scripted readers in place of the server, both
    rounds on a scripted store that reads as settled. The first reader
    answers every question with its gold and must score clean on all of them;
    the second answers with another value of the episode and must score clean on
    none at depth 2 and up (depth 1 has no other value). The gates and `--out`
    read the first reader's rows."""

    def reader(pick: Callable[[Question], str]) -> Post:
        return _scripted_post(args, depths, run_id, pick)

    print("dry run: no server. Scripted reader 1 answers the gold value:")
    gold, table, settles = await _run_depths(args, depths, run_id, reader(lambda q: q.gold))
    print("\nScripted reader 2 answers another value of the episode:")
    other, _, _ = await _run_depths(
        args, depths, run_id, reader(lambda q: next(iter(q.earlier + q.later), ""))
    )
    code = _finish(args, depths, run_id, run_metadata({}), gold, table, settles)
    missed = sum(not r["clean_correct"] for r in gold)
    passed = sum(r["clean_correct"] for r in other if r["depth"] >= 2)
    if missed or passed:
        print(
            f"dry self-check failed: {missed} gold answer(s) not clean, "
            f"{passed} answer(s) with another value clean",
            file=sys.stderr,
        )
        return 1
    print("\ndry self-check passed: gold answers are clean, answers with another value are not")
    return code


async def _audit_blocker() -> str:
    """Why `--audit-out` cannot run, or "" when it can. The audit follows the
    asks and reads versions the run erases when it ends, so what it needs is
    checked before the first write."""
    if not os.environ.get("OPENAI_API_KEY"):
        # Without it the audit labels only byte-identical pairs and still names its judge.
        return "--audit-out needs OPENAI_API_KEY for the audit's judge"
    try:
        await supersession_audit.connect()
    except Exception as e:  # noqa: BLE001 — any failed connect is one refusal, before the spend
        return f"--audit-out cannot reach ClickHouse through the server's .env: {e}"
    return ""


async def server_drops(cl: httpx.AsyncClient, base: str) -> dict[str, Any] | None:
    """The telemetry the server dropped, read when the run ends: the `events`
    block of `GET /v1/health?include=events`, the totals of the process that
    answered. A request whose ledger row was dropped was still served, and
    these counters are the only record that tells the two apart. None, with a
    warning, when the server does not answer with the block."""
    try:
        r = await cl.get(base + "/v1/health", params={"include": "events"}, timeout=5.0)
        events = r.json().get("events")
    except (httpx.RequestError, ValueError, AttributeError):  # no answer, or no JSON object
        events = None
    if not isinstance(events, dict):
        print(
            "warning: server_drops is null: the server did not answer "
            "/v1/health?include=events with its events block",
            file=sys.stderr,
        )
        return None
    return events


async def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    depths = [int(x) for x in args.depths.split(",") if x.strip()]
    run_id = uuid.uuid4().hex[:6]
    if args.gate:
        # Named before the first write: no result chooses the arm that gates.
        print(
            f"gating comparison: the {GATING_ARM} arm's two-fact minus one-fact accuracy; "
            f"the {ARMS[0]} arm's is descriptive"
        )
    if args.dry:
        return await _dry(args, depths, run_id)
    tok = args.token
    if not tok:
        print("need --token or LOOM_API_KEY", file=sys.stderr)
        return 2
    if args.audit_out and (blocker := await _audit_blocker()):
        print(blocker, file=sys.stderr)
        return 2
    async with httpx.AsyncClient() as cl:
        health = await cl.get(args.base_url + "/v1/health", timeout=5.0)
        if health.status_code != 200:
            print(f"server unhealthy: {health.status_code}", file=sys.stderr)
            return 2
        instrument = run_metadata(health.json())

        async def send(path: str, body: dict[str, Any]) -> dict[str, Any]:
            return await _send(cl, args.base_url, path, body, tok)

        async def post(path: str, body: dict) -> dict:
            out = await send(path, body)
            if out.get("_err"):
                raise RuntimeError(f"{path}: {out}")
            return out

        # ONE entity per namespace: the PI paradigm isolates a single
        # entity per episode. Near-identical template sentences of
        # different entities in one namespace sit above the conflict
        # threshold (only the subject differs) and flag each other,
        # which is a bench artifact, not same-entity interference.
        async def register(ns: str, ep: int, depth: int) -> bool:
            # Before the registration: one that landed without its reply is erased too.
            remember_bench_namespace(args.org, ns)
            return await register_bench_namespace(
                post,
                org=args.org,
                namespace=ns,
                description=f"PI depth {depth} episode {ep}",
                keep=args.keep_namespaces,
            )

        async with erase_on_exit(post, org=args.org, keep=args.keep_namespaces):
            items, table, settles = await _run_depths(args, depths, run_id, send, register)
            # Read for the header alone: a run that writes none does not ask.
            drops = await server_drops(cl, args.base_url) if args.out else None
            # The table, the gate and --out come first: a failed audit keeps the answers.
            code = _finish(args, depths, run_id, instrument, items, table, settles, drops)
            if args.audit_out:
                # After the last depth's settled round, and inside the block:
                # its exit erases the versions the audit reads.
                record = await supersession_audit.audit(
                    args.org, sorted({r["namespace"] for r in items}), sample=0
                )
                Path(args.audit_out).write_text(
                    json.dumps(record, indent=1, default=str), encoding="utf-8"
                )
                print(f"wrote {args.audit_out}")
    return code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
