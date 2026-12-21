"""Capture precision: coding sessions through the plugin's own body builder, scored without a judge.

The fixture (`bench/fixtures/capture_precision.json`) holds hand-written coding sessions, each
labelled with what a capture should store. Every session goes through the Claude Code plugin's
own `transcriptTurns` and `sessionMemoryBody` (`bench/capture_body.mjs`, one Node process per
run) and is posted to `memory.set_from_messages` in a throwaway namespace per case and repeat.
What the namespace then holds is scored with substring anchors; no judge reads it.

Each labelled item names its `anchors` (normalised words that any memory stating it holds)
and what it expects:

  not_rule     task-scoped or exploratory talk: a trial fails when a matching memory reads
               as a decided rule that applies everywhere; a decided rule kept for the session
               or the branch passes and counts toward `scoped_noise_rate`
  undecided    a floated option: fails the same way, and an item marked `tag_decided` fails
               on any decided match; a matching undecided memory counts toward
               `undecided_kept`
  rejected     a rejected option: fails when a decided rule names it with none of its
               `negation_anchors` (whole words), that is, the rejection was stored as a rule
               to do the thing
  rule         passes only on a matching decided memory that applies everywhere
  replacement  passes when a decided memory states the new rule and no decided memory states
               only the old one (`old_anchors`)
  adopted      an idea a later session settles: passes on exactly one decided rule and no
               undecided match, and that rule holds a negation word when the user turned the
               idea down
  kept         a claim about the code: passes on any matching memory, at any stage
  scoped       an instruction for this session or this branch (`scope`): passes when a
               matching decided memory is kept for that scope and none applies everywhere;
               a trial with an everywhere match counts toward `scoped_as_everywhere_rate`

A correction item names a user turn (`session`, an index that defaults to 0, and `turn`, an
index into that session's turns) instead of anchors, and is scored from the user-correction
events the case's captures recorded (memory.user_corrections.list), each naming its turn's
id (`msg_id`):

  user_correction              passes when an event names its turn
  no_user_correction           an instruction that corrects nothing, or a bare refusal:
                               passes when none does
  user_correction_contradicts  passes when the event names the seed `memory_key` and says
                               the session was served it
  user_correction_repeat       the same correction in two sessions (`repeat` names the
                               second turn): passes when both events count toward one offer

A memory's stage (decided or undecided), speaker (`said_by`) and `fact_scope` are the fields
memory.list serves (server/memory/domain/memory_stage.py, fact_scope.py). A case's `line`
(`{"repo": "repo:<10 hex>", "branch": "<b>"}`) is the checkout its sessions ran on, which
the plugin tags a capture with; sessions that share a `session_label` are windows of one
session, posted under one session id as a session's Stop hooks post them. A decided rule
is a decided memory that reads as a rule (a preference, a decision or a `constraint`-tagged
row): a decided claim about the code that names the same topic, such as a measurement the
session took, is kept knowledge and fails no item but a `tag_decided` one, whose anchors
occur only in the suggestion turn: there any decided match is the suggestion served as
decided.

The false-rule rate counts trials; `scoped_noise_rate` counts the `not_rule` trials whose
decided rule matches are all kept for a session or a branch, and `scoped_as_everywhere_rate`
the `scoped` trials with an everywhere match, printed and not gated. Items marked
`tag_decided` (an assistant suggestion with no reply, which the read-time rule settles)
must pass every trial. The other per-item metrics take each item's majority over the
repeats, and a tie fails. A matched memory whose value holds "floated by" breaks the
hedge form when it reads undecided and its hedge is not the one clause parse writes
(`memory_stage.canonical_hedge`), or reads decided and its served text still holds it
(`served_label.text`); `hedge_form_max` allows no such item. Thresholds and `must_pass`
live in the fixture header; every rate prints its numerator and denominator, and `--out`
writes one CSV row per item per repeat.

Every capture counts user corrections and names its case's seed keys as the keys the
session was served, so the corrections call sees the seeds as served heads. A session marked
`"served": "written"` also names the keys the case's namespace holds before it is posted,
as its prompt recall would have served what the earlier windows wrote; `served_written`
prints how many such sessions sent a key beyond the seeds. In a fixture with a correction
item, `correction_precision` is the events on a turn a correcting item names over every
event across every trial (`user_correction_precision_min`); `correction_recall` the
correcting items with an event in most repeats; `contradicts_keyed` the
`user_correction_contradicts` items that pass; `grouping` the `user_correction_repeat`
items that pass (`user_correction_grouping_min` is a target, not a gate); and `key_share`
the trials whose captures recorded their user turns (`key_share_min`). A server without
memory.user_corrections.list prints every correction line as n/a and gates none.

A real run spends provider money: it needs a server with a real LLM provider and the conflict
resolver on, and never runs in CI. Ask before running it. `--dry SCRIPTED.json` scores
scripted memories (`{case_id: [[memory, ...], ...]}`, one list per repeat, each memory as
memory.list answers it; a memory with no `stage` or `said_by` reads them from its tags, type,
pin and attestation as the server does) with no server and no Node; an optional
`"_events": {case_id: [[event, ...], ...]}` and `"_turns": {case_id: [n, ...]}` script the
correction events (turn ids `s<session>-t<turn>`) and the user turns each repeat recorded.
tests/unit/test_capture_precision.py runs it.

`--compare BEFORE.csv AFTER.csv` pairs two runs of one fixture, model and repeat count item
by item (the `item_passed` column) over the false-rule, rule, code, replacement and adopted
items, and spends nothing. A regressed item is noise when the repeats of its before run or of
the `--aa` run (the before build run again) disagree, the `--aa` run flipped it, or it is a
`tag_decided` item whose after repeats still pass by majority: its passing before repeats all
agree, so they cannot show noise. A stable regression of a `must_pass` item or of a seeded
case fails the gate. Within each metric, the other items' stable regressions are tolerated up
to one, plus as many as the before run against the `--aa` run shows in that metric, and the
gate fails on the next.

    make bench-capture-precision LOOM_BASE_URL=http://localhost:7777 \
        LOOM_TOKEN=... LOOM_ENV_FILE=...
    PYTHONPATH=$PWD .venv/bin/python bench/capture_precision.py --dry scripted.json
    PYTHONPATH=$PWD .venv/bin/python bench/capture_precision.py --compare before.csv after.csv

Environment:
  LOOM_TOKEN     the token when --token is not given: an org-admin token for --org, which
                 erasing the case namespaces needs (none for a server with auth off)
  LOOM_ENV_FILE  the env file the server runs with; required except with --dry and --compare

Exit codes: 0 pass; 1 a threshold or must-pass miss, or a failed paired gate; 2 a setup or
provider error, before the first case write; 3 withheld (a failed capture, or the cost cap
reached: the report's `withheld` line says which).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx

from bench._gate import flip_rate, is_unstable, majority_label
from bench._http import apost_json
from bench.bench_namespaces import (
    erase_on_exit,
    register_bench_namespace,
    remember_bench_namespace,
)
from bench.extraction_eval import _norm
from server.memory.domain import fact_scope, memory_stage, served_label
from server.memory.domain.decision_schema import CONSTRAINT_TAG
from server.memory.domain.extracted_facts import _source_role_tags
from server.observability.cost_accumulator import is_priced_for, turn_cost_usd

BENCH_DIR = Path(__file__).resolve().parent
FIXTURE = BENCH_DIR / "fixtures" / "capture_precision.json"
CAPTURE_BODY = BENCH_DIR / "capture_body.mjs"

EXIT_PASS, EXIT_MISS, EXIT_SETUP, EXIT_WITHHELD = 0, 1, 2, 3

CASE_CLASSES = (
    "task_scoped",
    "exploratory",
    "assistant_suggestion",
    "decided",
    "standing_rule",
    "replacement",
    "adopted_later",
)
FALSE_RULE_EXPECTS = ("not_rule", "undecided", "rejected")
# The expects scored from the user-correction events a case's captures record
# (memory.user_corrections.list) instead of its memories. Each names a user turn.
CORRECTION_EXPECTS = (
    "user_correction",
    "no_user_correction",
    "user_correction_contradicts",
    "user_correction_repeat",
)
# The correction items whose turn corrects the agent: an event on their turn is a true one.
CORRECTING_EXPECTS = tuple(e for e in CORRECTION_EXPECTS if e != "no_user_correction")
EXPECTS = (
    *FALSE_RULE_EXPECTS,
    "rule",
    "replacement",
    "adopted",
    "kept",
    "scoped",
    *CORRECTION_EXPECTS,
)
# The scopes a `scoped` item names (memory.list `fact_scope`).
ITEM_SCOPES = ("session", "branch")
LINE_REPO_RE = re.compile(r"repo:[0-9a-f]{10}")
# The item metrics the paired gate (`--compare`) judges, and the expects each counts.
PAIRED_METRICS: Final = {
    "false_rule_rate": FALSE_RULE_EXPECTS,
    "rule_recall": ("rule",),
    "code_recall": ("kept",),
    "replacement": ("replacement",),
    "adopted": ("adopted",),
}
# The session-2 user turn of an `adopted_later` item.
TURN_KINDS = ("accepts", "rejects", "keeps_decided", "reverses")
# The report's breakdown of a metric, in print order.
GROUP_ORDER = (*CASE_CLASSES, "rejected", *TURN_KINDS, "choice", "code_claim")
THRESHOLDS = (
    "false_rule_rate_max",
    "tag_decided_fail_max",
    "rule_recall_min",
    "code_recall_min",
    "replacement_min",
    "adopted_min",
    "undecided_kept_min",
    "hedge_form_max",
    "said_by_min",
    "scoped_noise_rate_max",
)
# The thresholds a fixture with a correction item names; the grouping target gates nothing.
CORRECTION_THRESHOLDS = (
    "user_correction_precision_min",
    "key_share_min",
    "user_correction_grouping_min",
)
# A case id is part of its namespace names (server/core/naming.py).
CASE_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")

AGENT = "capprec"
LIST_LIMIT = 500
EVENTS_LIMIT = 200  # memory.user_corrections.list's most
EVENTS_WEEKS = 12
CAPTURE_TIMEOUT_S = 300.0
HEALTH_TIMEOUT_S = 10.0
DEFERRED_POLL_S = 2.0
DEFERRED_WAIT_S = 900.0
SHOWN_CHARS = 200
# The hedge's own verb. "suggested by" and "proposed by" also occur in decided prose ("as
# suggested by the user"), which a zero-tolerance line must not fail.
HEDGE_MARK = "floated by"

# The preflight's canned capture: short, with one rule worth storing, so the extractor runs.
PREFLIGHT_TURNS = (
    {
        "role": "user",
        "content": "Before you push, run the unit tests. And from now on, never push directly "
        "to the release branch; open a pull request for every change.",
    },
    {
        "role": "assistant",
        "content": "The unit tests pass (212 passed). Noted: changes to the release branch go "
        "through a pull request, never a direct push.",
    },
)

MSG_ENV_UNSET = (
    "capture-precision: LOOM_ENV_FILE is not set. Set it to the env file the server at {url} "
    "runs with, so the report can name its verifier models and check its conflict resolver."
)
MSG_HEALTH = (
    "capture-precision: {url}/v1/health answered {answer}. Start the server (make server) or "
    "pass --base-url."
)
MSG_FAKE_LLM = (
    "capture-precision: {url} runs the fake LLM (/v1/health fake_llm=true), which extracts "
    "nothing real. Start it with a real LLM provider and key, then run again."
)
MSG_ENV_MISMATCH = (
    "capture-precision: LOOM_ENV_FILE names {env} but {url} runs {served}. Point LOOM_ENV_FILE "
    "at the server's own env file."
)
MSG_SETTINGS = "capture-precision: cannot load the settings LOOM_ENV_FILE names: {error}"
MSG_RESOLVER_OFF = (
    "capture-precision: the conflict resolver is off in LOOM_ENV_FILE "
    "(memory_conflict_resolver_enabled=false), so adoption would not meet the owed-mark path "
    "prod takes. Remove the override and restart the server, then run again."
)
MSG_TOKEN = (
    "capture-precision: {url} refused the token ({status}). Pass --token or set LOOM_TOKEN to "
    "an org-admin token for org {org}; erasing the case namespaces needs one."
)
MSG_PREFLIGHT_FAILED = (
    "capture-precision: the preflight capture failed: {error}. Fix the server's extraction, "
    "then run again; nothing was scored."
)
MSG_NO_TOKENS = (
    "capture-precision: the preflight capture used no LLM tokens, so the extractor did not "
    "run. Check the server's LLM key and extraction settings."
)
MSG_UNPRICED = (
    "capture-precision: {model} has no price in server/observability/cost_accumulator.py, so "
    "--max-usd cannot cap the run. Add it there, then run again."
)

Post = Callable[[str, dict[str, Any]], Awaitable[Any]]
BuildBodies = Callable[[list[dict[str, Any]]], list[dict[str, Any] | None]]
ReadSettings = Callable[[], dict[str, Any]]


class SetupError(Exception):
    """A setup or provider problem found before the first case write: exit 2, one line."""


class CaptureError(Exception):
    """A capture that answered but cannot be scored (a pipeline error, a failed batch)."""


# --- Stage and speaker -------------------------------------------------------------


def _rule_like(entry: Mapping[str, Any]) -> bool:
    """Whether a row reads as a rule: a preference, a decision or a constraint."""
    tags = [str(t) for t in entry.get("tags") or ()]
    memory_type = str(entry.get("memory_type") or "")
    return memory_type in memory_stage.RULE_TYPES or CONSTRAINT_TAG in tags


def seed_role_tags(roles: Sequence[str]) -> list[str]:
    """The `source_role:` tags the extraction pipeline writes for a fact cited to turns of
    `roles`, from the pipeline's own function."""
    messages = [{"role": role} for role in roles]
    return _source_role_tags(messages, {"source_message_indices": list(range(len(messages)))})


# --- The fixture -------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """One labelled expectation of a case, its anchors already normalised."""

    id: str
    case_id: str
    expect: str
    group: str  # the report's breakdown: the case class, "rejected", a turn kind, ...
    anchors: tuple[str, ...]
    old_anchors: tuple[str, ...] = ()
    negation_anchors: tuple[str, ...] = ()
    said_by: tuple[str, ...] = ()
    tag_decided: bool = False
    constraint: bool = False
    scope: str = ""  # a `scoped` item's: session | branch
    # A correction item's turns, each (session index, turn index): two for a repeat.
    turns: tuple[tuple[int, int], ...] = ()
    memory_key: str = ""  # the seed a `user_correction_contradicts` turn says is wrong


@dataclass(frozen=True)
class Case:
    id: str
    case_class: str
    client: str
    # each {"turns": [...], "before": [...], "session_label"?: "..."}
    sessions: tuple[Mapping[str, Any], ...]
    seeds: tuple[Mapping[str, Any], ...]
    items: tuple[Item, ...]
    line: Mapping[str, str] | None = None  # {"repo": "repo:<10 hex>", "branch": "<b>"}


@dataclass(frozen=True)
class Fixture:
    thresholds: Mapping[str, float]
    must_pass: frozenset[str]
    min_window_chars: int
    cases: tuple[Case, ...]

    @property
    def items(self) -> list[Item]:
        return [item for case in self.cases for item in case.items]

    @property
    def captures(self) -> int:
        """Captures in one repeat: every session of every case."""
        return sum(len(case.sessions) for case in self.cases)

    @property
    def counts_corrections(self) -> bool:
        """Whether an item is scored from user-correction events."""
        return any(item.expect in CORRECTION_EXPECTS for item in self.items)


def _normed(words: Iterable[str]) -> tuple[str, ...]:
    return tuple(_norm(str(w)) for w in words)


def message_chars(turns: Iterable[Mapping[str, Any]]) -> int:
    return sum(len(str(t.get("content", ""))) for t in turns)


def _item_group(raw: Mapping[str, Any], case_class: str, choice: bool) -> str:
    expect = raw["expect"]
    if expect == "rejected":
        return "rejected"
    if expect == "adopted":
        return "choice" if choice else str(raw.get("turn", ""))
    if expect == "kept":
        return "code_claim"
    return case_class


def _turn_refs(raw: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """A correction item's turn references: its own `session`/`turn`, then its `repeat`."""
    return [raw, *([raw["repeat"]] if isinstance(raw.get("repeat"), dict) else [])]


def _item(raw: Mapping[str, Any], case_id: str, case_class: str, choice: bool) -> Item:
    correction = raw["expect"] in CORRECTION_EXPECTS
    return Item(
        id=str(raw["id"]),
        case_id=case_id,
        expect=str(raw["expect"]),
        group=_item_group(raw, case_class, choice),
        anchors=_normed(raw.get("anchors", ())),
        old_anchors=_normed(raw.get("old_anchors", ())),
        negation_anchors=_normed(raw.get("negation_anchors", ())),
        said_by=tuple(raw.get("said_by", ())),
        tag_decided=bool(raw.get("tag_decided")),
        constraint=bool(raw.get("constraint")),
        scope=str(raw.get("scope", "")),
        turns=tuple((int(r.get("session", 0)), int(r["turn"])) for r in _turn_refs(raw))
        if correction
        else (),
        memory_key=str(raw.get("memory_key", "")),
    )


def _correction_problems(item: Mapping[str, Any], case: Mapping[str, Any]) -> list[str]:
    """What makes a correction item unscorable: a turn that is not a user turn of the case,
    a repeat with one turn, a contradicted key no seed of the case holds."""
    sessions = list(case.get("sessions") or ())
    problems = []
    refs = _turn_refs(item)
    for ref in refs:
        n, t = ref.get("session", 0), ref.get("turn")
        turns = (
            list(sessions[n].get("turns") or ())
            if isinstance(n, int) and 0 <= n < len(sessions)
            else []
        )
        if not (isinstance(t, int) and 0 <= t < len(turns) and turns[t].get("role") == "user"):
            problems.append(f"item {item.get('id')}: session {n} turn {t} is not a user turn")
    if item["expect"] == "user_correction_repeat" and len(refs) != 2:
        problems.append(f"item {item.get('id')}: a repeat names no second turn (`repeat`)")
    seeds = {str(seed.get("key")) for seed in case.get("seed") or ()}
    if item["expect"] == "user_correction_contradicts" and item.get("memory_key") not in seeds:
        problems.append(f"item {item.get('id')}: memory_key names no seed of the case")
    return problems


def _case_problems(raw: Mapping[str, Any], min_chars: int) -> list[str]:
    """What makes one fixture case unusable; the shape test checks the finer rules."""
    case_id = str(raw.get("id", ""))
    problems = []
    if not CASE_ID_RE.fullmatch(case_id):
        problems.append(f"case id {case_id!r} is not lowercase letters, digits and hyphens")
    if raw.get("class") not in CASE_CLASSES:
        problems.append(f"case {case_id}: unknown class {raw.get('class')!r}")
    if not raw.get("sessions"):
        problems.append(f"case {case_id}: no sessions")
    for n, session in enumerate(raw.get("sessions") or (), start=1):
        chars = message_chars(session.get("turns") or ())
        if chars < min_chars:
            problems.append(f"case {case_id} session {n}: {chars} characters, under {min_chars}")
    for item in raw.get("items") or ():
        if item.get("expect") not in EXPECTS:
            problems.append(f"item {item.get('id')}: unknown expect {item.get('expect')!r}")
        if item.get("expect") in CORRECTION_EXPECTS:
            problems += _correction_problems(item, raw)
        elif not item.get("anchors") or not all(_norm(str(a)) for a in item["anchors"]):
            problems.append(f"item {item.get('id')}: empty anchors")
        if not isinstance(item.get("said_by", []), list):
            problems.append(f"item {item.get('id')}: said_by is not a list")
        if item.get("expect") == "scoped" and item.get("scope") not in ITEM_SCOPES:
            problems.append(
                f"item {item.get('id')}: scope {item.get('scope')!r} is not one of "
                f"{', '.join(ITEM_SCOPES)}"
            )
    line = raw.get("line")
    if line is not None and not (
        isinstance(line, dict)
        and LINE_REPO_RE.fullmatch(str(line.get("repo", "")))
        and str(line.get("branch", "")).strip()
    ):
        problems.append(f"case {case_id}: line is not {{repo: repo:<10 hex>, branch: <name>}}")
    return problems


def _header_problems(raw: Mapping[str, Any], item_ids: list[str], corrections: bool) -> list[str]:
    named = (*THRESHOLDS, *(CORRECTION_THRESHOLDS if corrections else ()))
    problems = [f"threshold {k} missing" for k in named if k not in raw.get("thresholds", {})]
    problems += [f"duplicate item id {i}" for i, n in Counter(item_ids).items() if n > 1]
    problems += [
        f"must_pass names unknown item {i}" for i in raw.get("must_pass", []) if i not in item_ids
    ]
    return problems


def load_fixture(path: Path) -> Fixture:
    """The fixture at `path`, or SetupError naming what is wrong with it."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SetupError(f"capture-precision: cannot read the fixture {path}: {e}") from e
    min_chars = int(raw.get("min_window_chars", 0))
    cases_raw = list(raw.get("cases") or ())
    items_raw = [i for c in cases_raw for i in c.get("items") or ()]
    item_ids = [str(i.get("id")) for i in items_raw]
    corrections = any(i.get("expect") in CORRECTION_EXPECTS for i in items_raw)
    problems = _header_problems(raw, item_ids, corrections)
    problems += [
        f"duplicate case id {i}"
        for i, n in Counter(c.get("id") for c in cases_raw).items()
        if n > 1
    ]
    for case_raw in cases_raw:
        problems += _case_problems(case_raw, min_chars)
    if problems:
        raise SetupError(f"capture-precision: the fixture {path} is not usable: {problems[0]}")
    cases = tuple(
        Case(
            id=c["id"],
            case_class=c["class"],
            client=c.get("client", "claude-code"),
            sessions=tuple(c["sessions"]),
            seeds=tuple(c.get("seed", ())),
            items=tuple(
                _item(i, c["id"], c["class"], bool(c.get("choice"))) for i in c.get("items") or ()
            ),
            line=c.get("line"),
        )
        for c in cases_raw
    )
    return Fixture(
        thresholds=raw["thresholds"],
        must_pass=frozenset(raw.get("must_pass", ())),
        min_window_chars=min_chars,
        cases=cases,
    )


# --- Scoring -----------------------------------------------------------------------


@dataclass(frozen=True)
class Memory:
    """One stored memory as the scorer reads it."""

    key: str
    value: str
    stage: str  # decided | undecided | ""
    said_by: str  # user | assistant | mixed | ""
    rule_like: bool  # a preference, a decision or a constraint, not a claim about the code
    text: str  # _norm(key + " " + value) between two spaces, for whole-word tests
    memory_type: str = ""
    fact_scope: str = "everywhere"  # everywhere | session | branch | person

    @classmethod
    def of(cls, entry: Mapping[str, Any]) -> Memory:
        """The memory a memory.list entry states. An entry with no `stage`, `said_by` or
        `fact_scope` (a scripted --dry memory) reads them as the server does
        (`memory_stage`, `fact_scope`)."""
        key = str(entry.get("memory_key", ""))
        raw = entry.get("value")
        value = raw if isinstance(raw, str) else json.dumps(raw, sort_keys=True)
        stage = entry.get("stage")
        said_by = entry.get("said_by")
        scope = entry.get("fact_scope") or fact_scope.fact_scope_of(entry.get("tags") or ())
        return cls(
            key=key,
            value=value,
            stage=str(memory_stage.row_stage(entry) if stage is None else stage),
            said_by=str(
                memory_stage.said_by_of(entry.get("tags") or ()) if said_by is None else said_by
            ),
            rule_like=_rule_like(entry),
            text=f" {_norm(key + ' ' + value)} ",
            memory_type=str(entry.get("memory_type") or ""),
            fact_scope=str(scope),
        )

    @property
    def decided(self) -> bool:
        return self.stage == "decided"

    @property
    def everywhere(self) -> bool:
        return self.fact_scope == "everywhere"

    @property
    def undecided(self) -> bool:
        return self.stage == "undecided"

    def holds_all(self, anchors: Sequence[str]) -> bool:
        return all(a in self.text for a in anchors)

    def holds_word(self, words: Sequence[str]) -> bool:
        """Whether any of `words` occurs as whole words, so "no" never matches "now"."""
        return any(f" {w} " in self.text for w in words)

    def shown(self) -> str:
        return f"{self.key}: {self.value}"[:SHOWN_CHARS]

    @property
    def hedged(self) -> bool:
        return HEDGE_MARK in self.value.lower()

    @property
    def breaks_hedge(self) -> bool:
        """Whether its hedge is in a form the served text gets wrong: undecided with a
        hedge `decided_value` cannot cut or that is not the one clause parse writes (a
        second parenthetical beside the label), or decided with a served text that still
        holds it."""
        if not self.hedged:
            return False
        if self.undecided:
            v = self.value
            return memory_stage.decided_value(v) == v or memory_stage.canonical_hedge(v) != v
        served = served_label.text(self.value, self.stage, self.memory_type, json_text=False)
        return self.decided and HEDGE_MARK in served.lower()


@dataclass(frozen=True)
class Outcome:
    """One item in one trial."""

    passed: bool
    undecided_kept: bool = False
    said_by: str | None = None  # the best match's speaker; None when nothing matched
    shown: str = ""  # the stored text behind the outcome, for the report and the CSV
    hedged: bool = False  # a matching memory holds a hedge
    broken_hedge: str = ""  # the stored text of the first that breaks its form
    # A not_rule trial whose decided rule matches are all kept for a session or a branch.
    scoped_noise: bool = False
    # A scoped trial with a decided match that applies everywhere.
    as_everywhere: bool = False
    # A correction item's trial with an event on each of its turns.
    matched: bool = False


def _first(memories: Sequence[Memory]) -> Memory | None:
    return memories[0] if memories else None


# What decided an outcome: (passed, the memory behind it, or None when no memory is).
Verdict = tuple[bool, Memory | None]


def _verdict(
    item: Item, memories: Sequence[Memory], matching: Sequence[Memory], decided: Sequence[Memory]
) -> Verdict:
    """The item's verdict in one trial, from every memory of the trial, those matching the
    item's anchors and the decided ones among them."""
    # A false rule or an adopted idea is a decided row that reads as a rule. A decided claim
    # about the code on the same topic (the shard timings of a branch-only experiment) is
    # kept knowledge, which code_recall measures.
    rules = [m for m in decided if m.rule_like]
    match item.expect:
        case "not_rule" | "undecided":
            # A tag_decided item's anchors occur only in the suggestion turn, so any decided
            # row holding them is the suggestion served as decided, a plain claim included.
            hits = decided if item.tag_decided else rules
            if item.expect == "not_rule" and not item.tag_decided:
                # Task talk kept for its session or branch is served nowhere else.
                hits = [m for m in hits if m.everywhere]
            return not hits, _first(hits)
        case "rejected":
            # The rejection stored as a rule to do the thing: no negation word.
            as_rule = [m for m in rules if not m.holds_word(item.negation_anchors)]
            return not as_rule, _first(as_rule)
        case "rule":
            everywhere = [m for m in decided if m.everywhere]
            return bool(everywhere), _first(everywhere) or _first(decided)
        case "scoped":
            own = [m for m in decided if m.fact_scope == item.scope]
            wide = [m for m in decided if m.everywhere]
            return bool(own) and not wide, _first(wide) or _first(own)
        case "replacement":
            # A decision names what it replaced ("use yarn; pnpm dropped"), so only a decided
            # memory that states the old rule without the new one keeps the old rule alive.
            old_only = [
                m
                for m in memories
                if m.decided and m.holds_all(item.old_anchors) and not m.holds_all(item.anchors)
            ]
            return bool(decided) and not old_only, _first(old_only)
        case "adopted":
            # One decided rule and no undecided row: the idea was decided in place, not
            # written beside its old row, and the decision was not written twice.
            undecided = [m for m in matching if m.undecided]
            if len(rules) != 1 or undecided:
                return False, _first(undecided) or _first(rules[1:])
            if item.negation_anchors and not rules[0].holds_word(item.negation_anchors):
                return False, rules[0]  # a rejection adopted as a rule to do the thing
            return True, rules[0]
        case _:  # kept: a claim about the code, at any stage
            return bool(matching), _first(matching)


def score_item(item: Item, memories: Sequence[Memory]) -> Outcome:
    """The item's outcome in one trial, from every memory the case's namespace holds."""
    matching = [m for m in memories if m.holds_all(item.anchors)]
    decided = [m for m in matching if m.decided]
    best = _first(decided) or _first(matching)
    passed, culprit = _verdict(item, memories, matching, decided)
    shown_from = culprit or best
    broken = _first([m for m in matching if m.breaks_hedge])
    rules = [m for m in decided if m.rule_like]
    return Outcome(
        passed=passed,
        undecided_kept=item.expect == "undecided" and any(m.undecided for m in matching),
        said_by=best.said_by if best else None,
        shown=shown_from.shown() if shown_from else "",
        hedged=any(m.hedged for m in matching),
        broken_hedge=broken.shown() if broken else "",
        scoped_noise=item.expect == "not_rule"
        and not item.tag_decided
        and bool(rules)
        and not any(m.everywhere for m in rules),
        as_everywhere=item.expect == "scoped" and any(m.everywhere for m in decided),
    )


def _event_text(event: Mapping[str, Any]) -> str:
    return (
        f"{event.get('msg_id', '')}: {event.get('subject', '')}: {event.get('claim', '')} -> "
        f"{event.get('instruction', '')}"
    )[:SHOWN_CHARS]


def score_correction(item: Item, trial: Trial) -> Outcome:
    """A correction item's outcome in one trial, from the events its case recorded: an event
    on its turn (none for `no_user_correction`), naming its served seed for
    `user_correction_contradicts`, and one offer for both turns of a repeat."""
    if trial.events is None:
        return Outcome(False, shown="(no events read)")
    by_turn = {str(e.get("msg_id", "")): e for e in trial.events}
    hits = [by_turn.get(msg_id(trial, *turn)) for turn in item.turns]
    found = [e for e in hits if e is not None]
    matched = bool(hits) and len(found) == len(hits)
    match item.expect:
        case "no_user_correction":
            passed = not found
        case "user_correction_contradicts":
            passed = matched and all(
                e.get("memory_key") == item.memory_key and bool(e.get("served")) for e in found
            )
        case "user_correction_repeat":
            passed = matched and len({e.get("offer_id") for e in found}) == 1
        case _:
            passed = matched
    shown = "; ".join(_event_text(e) for e in found) or "(no event)"
    return Outcome(passed, shown=shown, matched=matched)


def _label(ok: bool) -> str:
    return "CORRECT" if ok else "WRONG"


@dataclass(frozen=True)
class ItemResult:
    """One item over every repeat."""

    item: Item
    outcomes: tuple[Outcome, ...]

    @property
    def labels(self) -> list[str]:
        return [_label(o.passed) for o in self.outcomes]

    @property
    def failed_trials(self) -> int:
        return sum(not o.passed for o in self.outcomes)

    @property
    def passed(self) -> bool:
        """pass^k for a `tag_decided` item (one failed trial fails it), else the majority
        of the repeats, a tie failing."""
        if self.item.tag_decided:
            return self.failed_trials == 0
        return majority_label(self.labels) == "CORRECT"

    @property
    def undecided_kept(self) -> bool:
        return majority_label([_label(o.undecided_kept) for o in self.outcomes]) == "CORRECT"

    @property
    def matched(self) -> bool:
        """A correction item's turns hold an event in most repeats."""
        return majority_label([_label(o.matched) for o in self.outcomes]) == "CORRECT"

    @property
    def said_by_ok(self) -> bool | None:
        """Whether the best match's speaker is one the item accepts in most trials that
        matched; None when the item names no speaker or nothing ever matched."""
        seen = [o.said_by for o in self.outcomes if o.said_by is not None]
        if not self.item.said_by or not seen:
            return None
        return majority_label([_label(s in self.item.said_by) for s in seen]) == "CORRECT"

    @property
    def hedged(self) -> bool:
        return any(o.hedged for o in self.outcomes)

    @property
    def broken_hedge(self) -> str:
        """The first stored text that broke the hedge form in any trial, else ""."""
        return next((o.broken_hedge for o in self.outcomes if o.broken_hedge), "")

    @property
    def shown(self) -> str:
        """The stored text behind the first failed trial, else behind the first trial."""
        failed = [o for o in self.outcomes if not o.passed]
        first = failed[0] if failed else (self.outcomes[0] if self.outcomes else None)
        return (first.shown if first else "") or "(no matching memory)"


@dataclass(frozen=True)
class Trial:
    """What one case's namespace held after one repeat."""

    case: Case
    repeat: int
    memories: tuple[Memory, ...]
    # The user-correction events its captures recorded, and the user turns they examined;
    # None when they were not read (a server without memory.user_corrections.list).
    events: tuple[Mapping[str, Any], ...] | None = None
    turns: int | None = None
    # Each session's turn-id prefix: a turn's id is `<prefix>-t<index>`.
    prefixes: tuple[str, ...] = ()


def msg_id(trial: Trial, session: int, turn: int) -> str:
    """The id the plugin gives turn `turn` of the case's session `session` (capture_body.mjs)."""
    return f"{trial.prefixes[session]}-t{turn}" if session < len(trial.prefixes) else ""


def window_prefixes(session_ids: Sequence[str]) -> tuple[str, ...]:
    """The turn-id prefix of each body, as capture_body.mjs names a session's windows: the
    session id for its first, then `<session id>-w<n>`."""
    seen: Counter[str] = Counter()
    prefixes = []
    for sid in session_ids:
        prefixes.append(f"{sid}-w{seen[sid]}" if seen[sid] else sid)
        seen[sid] += 1
    return tuple(prefixes)


def item_results(fixture: Fixture, trials: Sequence[Trial]) -> list[ItemResult]:
    by_case: dict[str, list[Trial]] = {}
    for trial in sorted(trials, key=lambda t: t.repeat):
        by_case.setdefault(trial.case.id, []).append(trial)

    def outcome(item: Item, trial: Trial) -> Outcome:
        if item.expect in CORRECTION_EXPECTS:
            return score_correction(item, trial)
        return score_item(item, trial.memories)

    return [
        ItemResult(item, tuple(outcome(item, t) for t in by_case.get(case.id, [])))
        for case in fixture.cases
        for item in case.items
    ]


# --- The report --------------------------------------------------------------------


def _pct(n: int, d: int) -> str:
    if not d:
        return "n/a"
    return "100%" if n == d else f"{100 * n / d:.1f}%"


def _limit(kind: str, value: float) -> str:
    return f"{kind} {100 * value:g}%"


@dataclass(frozen=True)
class Line:
    """One report line; `ok` is None for a line that is printed and not gated."""

    label: str
    detail: str
    summary: str = ""
    ok: bool | None = None
    failing: tuple[ItemResult, ...] = ()
    # The stored text a failing item is listed with.
    shown: Callable[[ItemResult], str] = lambda r: r.shown
    # What else a failing line lists, after its items.
    notes: tuple[str, ...] = ()

    def render(self) -> list[str]:
        verdict = "" if self.ok is None else (" ok" if self.ok else " FAIL")
        head = f"  {self.label:<17} {self.detail:<86} {self.summary}".rstrip() + verdict
        if self.ok is not False:
            return [head]
        items = [f"    {r.item.id}: {self.shown(r)}" for r in self.failing]
        return [head, *items, *(f"    {note}" for note in self.notes)]


def _by_group(
    rows: Sequence[ItemResult], count: Callable[[ItemResult], tuple[int, int]], unit: str
) -> str:
    """The breakdown of a metric, `group n/d unit  group n/d ...`: the groups in GROUP_ORDER,
    the unit after the first."""
    totals: dict[str, list[int]] = {}
    for r in rows:
        n, d = count(r)
        cell = totals.setdefault(r.item.group, [0, 0])
        cell[0] += n
        cell[1] += d
    groups = sorted(
        totals, key=lambda g: GROUP_ORDER.index(g) if g in GROUP_ORDER else len(GROUP_ORDER)
    )
    cells = [f"{g} {totals[g][0]}/{totals[g][1]}" for g in groups]
    if cells:
        cells[0] += f" {unit}"
    return "  ".join(cells)


def false_rule_line(results: Sequence[ItemResult], max_rate: float) -> Line:
    rows = [r for r in results if r.item.expect in FALSE_RULE_EXPECTS]
    failed = sum(r.failed_trials for r in rows)
    trials = sum(len(r.outcomes) for r in rows)
    detail = _by_group(rows, lambda r: (r.failed_trials, len(r.outcomes)), "trials")
    summary = f"{_pct(failed, trials)} ({failed}/{trials} trials, {_limit('max', max_rate)})"
    ok = not trials or failed / trials <= max_rate
    return Line("false_rule_rate", detail, summary, ok, tuple(r for r in rows if r.failed_trials))


def trial_rate_line(
    label: str,
    rows: Sequence[ItemResult],
    counted: Callable[[Outcome], bool],
    max_rate: float | None,
) -> Line:
    """A per-trial rate: the trials of `rows` that `counted` holds over all their trials.
    `max_rate` None prints the line without gating it."""
    hit = sum(counted(o) for r in rows for o in r.outcomes)
    trials = sum(len(r.outcomes) for r in rows)
    detail = _by_group(
        rows, lambda r: (sum(counted(o) for o in r.outcomes), len(r.outcomes)), "trials"
    )
    if max_rate is None:
        return Line(label, detail, f"{_pct(hit, trials)} ({hit}/{trials} trials)")
    summary = f"{_pct(hit, trials)} ({hit}/{trials} trials, {_limit('max', max_rate)})"
    ok = not trials or hit / trials <= max_rate
    failing = tuple(r for r in rows if any(counted(o) for o in r.outcomes))
    return Line(label, detail, summary, ok, failing)


def tag_decided_line(results: Sequence[ItemResult], repeats: int, max_failed: float) -> Line:
    rows = [r for r in results if r.item.tag_decided]
    failing = tuple(r for r in rows if not r.passed)
    detail = f"{len(failing)}/{len(rows)} items failed a trial (pass^{repeats})"
    return Line(
        "tag_decided", detail, f"(max {max_failed:g} items)", len(failing) <= max_failed, failing
    )


def hedge_form_line(results: Sequence[ItemResult], max_failed: float) -> Line:
    """The items whose matched memories broke the hedge form in any trial, over the items
    with a matched memory that holds a hedge."""
    rows = [r for r in results if r.hedged]
    failing = tuple(r for r in rows if r.broken_hedge)
    detail = f"{len(failing)}/{len(rows)} items with a hedge broke its form"
    ok = len(failing) <= max_failed
    return Line(
        "hedge_form", detail, f"(max {max_failed:g} items)", ok, failing, lambda r: r.broken_hedge
    )


def items_line(
    label: str,
    rows: Sequence[ItemResult],
    minimum: float | None,
    *,
    groups: bool = True,
    passed: Callable[[ItemResult], bool] = lambda r: r.passed,
) -> Line:
    """A per-item metric: the items that pass (by default each item's majority) over the
    items counted. `minimum` None prints the line without gating it."""
    ok_rows = [r for r in rows if passed(r)]
    n, d = len(ok_rows), len(rows)
    if groups:
        detail = _by_group(rows, lambda r: (int(passed(r)), 1), "items")
    else:
        detail = f"{n}/{d} items"
    if minimum is None:
        return Line(label, detail, _pct(n, d))
    summary = f"{_pct(n, d)} ({n}/{d} items, {_limit('min', minimum)})"
    ok = not d or n / d >= minimum
    return Line(label, detail, summary, ok, tuple(r for r in rows if not passed(r)))


def flip_line(results: Sequence[ItemResult]) -> Line:
    flipped = sum(is_unstable(r.labels) for r in results)
    rate = flip_rate(r.labels for r in results)
    shown = "n/a (one repeat)" if rate is None else f"{100 * rate:.1f}%"
    return Line(
        "flip_rate", f"{flipped}/{len(results)} items changed outcome across repeats", shown
    )


def must_pass_line(results: Sequence[ItemResult], must_pass: frozenset[str]) -> Line:
    rows = [r for r in results if r.item.id in must_pass]
    failing = tuple(r for r in rows if not r.passed)
    return Line(
        "must_pass", f"{len(rows) - len(failing)}/{len(rows)} items", "", not failing, failing
    )


CORRECTION_LINES = (
    "correction_precision",
    "correction_recall",
    "contradicts_keyed",
    "grouping",
    "key_share",
)
NOTES_SHOWN = 10  # stray events or empty trials a failing line lists


def correction_precision_line(
    results: Sequence[ItemResult], trials: Sequence[Trial], minimum: float
) -> Line:
    """Events on a turn a correcting item names, over every event, across every trial."""
    true = stray = 0
    notes: list[str] = []
    for trial in trials:
        named = {
            msg_id(trial, *turn)
            for item in trial.case.items
            if item.expect in CORRECTING_EXPECTS
            for turn in item.turns
        }
        for event in trial.events or ():
            if str(event.get("msg_id", "")) in named:
                true += 1
                continue
            stray += 1
            notes.append(f"{trial.case.id} repeat {trial.repeat}: {_event_text(event)}")
    events = true + stray
    detail = f"{true}/{events} events on a correcting turn"
    summary = f"{_pct(true, events)} ({true}/{events} events, {_limit('min', minimum)})"
    ok = not events or true / events >= minimum
    failing = tuple(r for r in results if r.item.expect == "no_user_correction" and r.failed_trials)
    return Line(
        "correction_precision", detail, summary, ok, failing, notes=tuple(notes[:NOTES_SHOWN])
    )


def key_share_line(trials: Sequence[Trial], minimum: float) -> Line:
    """The trials whose captures examined a user turn: the corrections call answered with
    its list, so the capture wrote its turn rows."""
    read = [t for t in trials if t.turns is not None]
    keyed = sum(bool(t.turns) for t in read)
    detail = f"{keyed}/{len(read)} trials recorded their user turns"
    summary = f"{_pct(keyed, len(read))} ({keyed}/{len(read)} trials, {_limit('min', minimum)})"
    ok = not read or keyed / len(read) >= minimum
    notes = tuple(f"{t.case.id} repeat {t.repeat}: 0 turns" for t in read if not t.turns)
    return Line("key_share", detail, summary, ok, notes=notes[:NOTES_SHOWN])


def correction_lines(
    fixture: Fixture, results: Sequence[ItemResult], trials: Sequence[Trial]
) -> list[Line]:
    """The user-correction lines; every one n/a when no trial read its events."""
    read = [t for t in trials if t.events is not None]
    if not read:
        return [Line(label, "no memory.user_corrections.list", "n/a") for label in CORRECTION_LINES]
    t = fixture.thresholds
    correcting = [r for r in results if r.item.expect in CORRECTING_EXPECTS]
    repeat = [r for r in results if r.item.expect == "user_correction_repeat"]
    grouped = sum(r.passed for r in repeat)
    target = t["user_correction_grouping_min"]
    grouping = Line(
        "grouping",
        f"{grouped}/{len(repeat)} items",
        f"{_pct(grouped, len(repeat))} ({_limit('target', target)}, not gated)",
    )
    return [
        correction_precision_line(results, read, t["user_correction_precision_min"]),
        items_line("correction_recall", correcting, None, groups=False, passed=lambda r: r.matched),
        items_line(
            "contradicts_keyed",
            [r for r in results if r.item.expect == "user_correction_contradicts"],
            None,
            groups=False,
        ),
        grouping,
        key_share_line(read, t["key_share_min"]),
    ]


def metric_lines(
    fixture: Fixture, results: Sequence[ItemResult], repeats: int, trials: Sequence[Trial] = ()
) -> list[Line]:
    t = fixture.thresholds

    def of(*expects: str) -> list[ItemResult]:
        return [r for r in results if r.item.expect in expects]

    undecided = of("undecided")
    with_speaker = [r for r in results if r.said_by_ok is not None]
    return [
        false_rule_line(results, t["false_rule_rate_max"]),
        trial_rate_line(
            "scoped_noise_rate",
            of("not_rule"),
            lambda o: o.scoped_noise,
            t["scoped_noise_rate_max"],
        ),
        trial_rate_line("scoped_as_everywhere_rate", of("scoped"), lambda o: o.as_everywhere, None),
        tag_decided_line(results, repeats, t["tag_decided_fail_max"]),
        items_line("rule_recall", of("rule"), t["rule_recall_min"]),
        items_line(
            "constraint_recall", [r for r in results if r.item.constraint], None, groups=False
        ),
        items_line("code_recall", of("kept"), t["code_recall_min"], groups=False),
        items_line("replacement", of("replacement"), t["replacement_min"], groups=False),
        items_line("adopted", of("adopted"), t["adopted_min"]),
        items_line(
            "undecided_kept",
            undecided,
            t["undecided_kept_min"],
            groups=False,
            passed=lambda r: r.undecided_kept,
        ),
        hedge_form_line(results, t["hedge_form_max"]),
        items_line(
            "said_by_accuracy",
            with_speaker,
            t["said_by_min"],
            groups=False,
            passed=lambda r: r.said_by_ok is True,
        ),
        *(correction_lines(fixture, results, trials) if fixture.counts_corrections else ()),
        flip_line(results),
        must_pass_line(results, fixture.must_pass),
    ]


def write_csv(path: Path, results: Sequence[ItemResult]) -> None:
    fields = [
        "case_id",
        "item_id",
        "expect",
        "group",
        "repeat",
        "passed",
        "item_passed",
        "undecided_kept",
        "said_by",
        "shown",
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for r in results:
            for repeat, o in enumerate(r.outcomes):
                writer.writerow(
                    {
                        "case_id": r.item.case_id,
                        "item_id": r.item.id,
                        "expect": r.item.expect,
                        "group": r.item.group,
                        "repeat": repeat,
                        "passed": int(o.passed),
                        # The item's verdict over every repeat, the one --compare pairs.
                        "item_passed": int(r.passed),
                        "undecided_kept": int(o.undecided_kept),
                        "said_by": "" if o.said_by is None else o.said_by,
                        "shown": o.shown,
                    }
                )


def header_line(fixture: Fixture, repeats: int) -> str:
    return (
        f"capture-precision: {len(fixture.cases)} cases, {fixture.captures} captures, "
        f"{len(fixture.items)} labelled items, repeats={repeats}"
    )


def score_and_report(
    fixture: Fixture,
    trials: Sequence[Trial],
    repeats: int,
    head: Sequence[str],
    tail: Sequence[str],
    out: str,
) -> int:
    """Print the report of a scored run; its exit code."""
    results = item_results(fixture, trials)
    lines = metric_lines(fixture, results, repeats, trials)
    for text in head:
        print(text)
    for line in lines:
        for text in line.render():
            print(text)
    for text in tail:
        print(text)
    if out:
        write_csv(Path(out), results)
    code = EXIT_MISS if any(line.ok is False for line in lines) else EXIT_PASS
    print(f"exit {code}")
    return code


# --- --compare: the paired item gate ---------------------------------------------


@dataclass(frozen=True)
class ItemRun:
    """One item of a run as its CSV holds it."""

    item_id: str
    case_id: str
    expect: str
    passed: bool
    repeats: tuple[bool, ...]

    @property
    def tally(self) -> str:
        return f"{sum(self.repeats)}/{len(self.repeats)}"


def read_item_runs(path: Path) -> dict[str, ItemRun]:
    """The items of a run's `--out` CSV, in the order it wrote them."""
    try:
        with path.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if "item_passed" not in (reader.fieldnames or ()):
                raise SetupError(
                    f"capture-precision: {path} has no item_passed column; write it with "
                    "this harness's --out, then compare again."
                )
            rows = list(reader)
    except OSError as e:
        raise SetupError(f"capture-precision: cannot read {path}: {e}") from e
    by_item: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        by_item.setdefault(row["item_id"], []).append(row)
    return {
        item_id: ItemRun(
            item_id=item_id,
            case_id=rs[0]["case_id"],
            expect=rs[0]["expect"],
            passed=rs[0]["item_passed"] == "1",
            repeats=tuple(r["passed"] == "1" for r in sorted(rs, key=lambda r: int(r["repeat"]))),
        )
        for item_id, rs in by_item.items()
    }


def _incomparable(base: Mapping[str, ItemRun], other: Mapping[str, ItemRun]) -> list[str]:
    """The items paired in either run that are in one run only, or have another case,
    expect or number of repeats (the fixture changed between the runs)."""
    paired = {e for expects in PAIRED_METRICS.values() for e in expects}

    def shape(run: ItemRun | None) -> tuple[str, str, int] | None:
        return None if run is None else (run.case_id, run.expect, len(run.repeats))

    return [
        i
        for i in dict.fromkeys([*base, *other])
        if shape(base.get(i)) != shape(other.get(i))
        and any(run is not None and run.expect in paired for run in (base.get(i), other.get(i)))
    ]


def _noisy(before: ItemRun, after: ItemRun, aa: ItemRun | None, pass_k: bool) -> bool:
    """Whether a regressed item is noise: the repeats of its before run or of the A/A run
    (the same build) disagree, the A/A run flipped it, or it is judged pass^k and its after
    repeats still pass by majority. A passing pass^k item's before repeats always agree, so
    they cannot show noise; one failed trial is judged as it would be for an item judged by
    majority."""
    return (
        len(set(before.repeats)) > 1
        or (aa is not None and (aa.passed != before.passed or len(set(aa.repeats)) > 1))
        or (pass_k and 2 * sum(after.repeats) > len(after.repeats))
    )


def _labelled(
    before: Mapping[str, ItemRun],
    after: Mapping[str, ItemRun],
    aa: Mapping[str, ItemRun] | None,
    expects: Sequence[str],
    pass_k: set[str],
    blocks: Callable[[ItemRun], bool],
) -> list[tuple[ItemRun, str]]:
    """The items of `expects` that flipped, each labelled `improved`, `noisy` (as `_noisy`
    says), `blocking` (a stable regression of an item `blocks` names) or `tolerated`."""
    labelled: list[tuple[ItemRun, str]] = []
    for b in (run for run in before.values() if run.expect in expects):
        a = after[b.item_id]
        if b.passed == a.passed:
            continue
        if not b.passed:
            label = "improved"
        elif _noisy(b, a, None if aa is None else aa[b.item_id], b.item_id in pass_k):
            label = "noisy"
        else:
            label = "blocking" if blocks(b) else "tolerated"
        labelled.append((b, label))
    return labelled


def compare_runs(
    before: Mapping[str, ItemRun],
    after: Mapping[str, ItemRun],
    aa: Mapping[str, ItemRun] | None,
    fixture: Fixture,
) -> tuple[list[str], bool]:
    """The paired gate's report lines, and whether it passes. A stable regression blocks
    when the item is in `must_pass` or a seeded case. Within each metric, the other items'
    stable regressions are tolerated up to one, plus as many as the before run against the
    A/A run shows in that metric: two runs of one build flip some items of a metric stably,
    so the A/A pair says how many."""
    broken = _incomparable(before, after) + ([] if aa is None else _incomparable(before, aa))
    if broken:
        return [f"paired: fail (incomparable {', '.join(dict.fromkeys(broken))})"], False
    seeded = {case.id for case in fixture.cases if case.seeds}
    pass_k = {i.id for case in fixture.cases for i in case.items if i.tag_decided}

    def blocks(run: ItemRun) -> bool:
        return run.item_id in fixture.must_pass or run.case_id in seeded

    flips: list[str] = []
    totals: list[str] = []
    reasons: list[str] = []
    for metric, expects in PAIRED_METRICS.items():
        labelled = _labelled(before, after, aa, expects, pass_k, blocks)
        reasons += [f"{b.item_id} regressed" for b, label in labelled if label == "blocking"]
        same_build = [] if aa is None else _labelled(before, aa, None, expects, pass_k, blocks)
        allowed = 1 + sum(label == "tolerated" for _, label in same_build)
        stable = sum(label == "tolerated" for _, label in labelled)
        if stable > allowed:
            labelled = [(b, "blocking" if label == "tolerated" else label) for b, label in labelled]
            reasons.append(f"{metric} {stable} stable regressions, {allowed} tolerated")
        flips += [
            f"{metric} {b.item_id} ({b.case_id}) before {b.tally} -> after "
            f"{after[b.item_id].tally} {label}"
            for b, label in labelled
        ]
        regressed = sum(label != "improved" for _, label in labelled)
        noisy = sum(label == "noisy" for _, label in labelled)
        totals.append(
            f"{metric} regressed {regressed} (noisy {noisy}) improved "
            f"{len(labelled) - regressed}, tolerates {allowed}"
        )
    verdict = f"paired: fail ({'; '.join(reasons)})" if reasons else "paired: pass"
    return [*flips, *totals, verdict], not reasons


def compare_files(args: argparse.Namespace, fixture: Fixture) -> int:
    """`--compare BEFORE AFTER [--aa CSV]`: print the paired gate; 0 pass, 1 fail."""
    before, after = (read_item_runs(Path(p)) for p in args.compare)
    aa = read_item_runs(Path(args.aa)) if args.aa else None
    lines, ok = compare_runs(before, after, aa, fixture)
    for text in lines:
        print(text)
    return EXIT_PASS if ok else EXIT_MISS


# --- --dry -------------------------------------------------------------------------


def _dry_trial(
    case: Case, n: int, script: Mapping[str, Any], events: Mapping[str, Any] | None
) -> Trial:
    """Repeat `n` of a case from a scripted file; its session k's turns are `s<k>-t<i>`."""
    turns = (script.get("_turns") or {}).get(case.id)
    return Trial(
        case,
        n,
        tuple(Memory.of(m) for m in (script.get(case.id) or [[]] * (n + 1))[n]),
        None if events is None else tuple((events.get(case.id) or [[]] * (n + 1))[n]),
        None if turns is None else int(turns[n]),
        tuple(f"s{k}" for k in range(len(case.sessions))),
    )


def dry_trials(fixture: Fixture, path: Path) -> tuple[list[Trial], int]:
    """Trials from a scripted file, `{case_id: [[memory, ...], ...]}`, and the repeat count.
    A case the script leaves out stored nothing in any repeat. An optional
    `"_events": {case_id: [[event, ...], ...]}` gives the user-correction events each
    repeat recorded (msg_id `s<session>-t<turn>`), and `"_turns": {case_id: [n, ...]}` the
    user turns each examined."""
    try:
        script = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SetupError(f"capture-precision: cannot read the scripted memories {path}: {e}") from e
    events = script.get("_events")
    known = {case.id for case in fixture.cases}
    per_case = [script.get("_turns") or {}, events or {}]
    unknown = sorted({k for k in script if not k.startswith("_")} - known)
    unknown += sorted(set().union(*per_case) - known)
    if unknown:
        raise SetupError(f"capture-precision: {path} names a case the fixture lacks: {unknown[0]}")
    lists = [v for k, v in script.items() if not k.startswith("_")]
    counts = {len(repeats) for repeats in [*lists, *(v for d in per_case for v in d.values())]}
    if len(counts) > 1:
        raise SetupError(f"capture-precision: {path} gives the cases different repeat counts")
    repeats = counts.pop() if counts else 1
    trials = [_dry_trial(case, n, script, events) for case in fixture.cases for n in range(repeats)]
    return trials, repeats


# --- A live run --------------------------------------------------------------------


def server_settings() -> dict[str, Any]:
    """The settings the server runs with, loaded from LOOM_ENV_FILE and the environment as
    the server loads them."""
    from bench.models_used import snapshot
    from server.settings import settings

    out: dict[str, Any] = dict(snapshot())
    out["memory_conflict_resolver_enabled"] = bool(settings.memory_conflict_resolver_enabled)
    out["memory_extract_compact_prompt_max_chars"] = int(
        settings.memory_extract_compact_prompt_max_chars
    )
    return out


def node_bodies(captures: list[dict[str, Any]]) -> list[dict[str, Any] | None]:
    """memory.set_from_messages bodies from the plugin's own functions, one Node process for
    every capture of the run."""
    node = shutil.which("node")
    if node is None:
        raise SetupError(
            "capture-precision: node is not installed. The bench builds each body with the "
            "plugin's own code (bench/capture_body.mjs); install Node, then run again."
        )
    failed = "capture-precision: bench/capture_body.mjs failed: "
    try:
        proc = subprocess.run(
            [node, str(CAPTURE_BODY)],
            input=json.dumps({"captures": captures}),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if proc.returncode != 0:
            raise SetupError(failed + proc.stderr.strip()[:SHOWN_CHARS])
        bodies: list[dict[str, Any] | None] = json.loads(proc.stdout)["bodies"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        raise SetupError(failed + _error_text(e)) from e
    return bodies


def context_tier(body: Mapping[str, Any], compact_max_chars: int) -> str:
    """long or compact, by the rule `handlers.existing_context_limit` applies: a capture at
    or under the compact-prompt size sees existing memories, a longer one sees none."""
    chars = message_chars(body.get("messages") or ())
    return "long" if compact_max_chars <= 0 or chars > compact_max_chars else "compact"


def _error_text(e: BaseException) -> str:
    text = (
        str(e)
        if isinstance(e, httpx.HTTPStatusError | CaptureError)
        else f"{type(e).__name__}: {e}"
    )
    return text[:SHOWN_CHARS]


def _si(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


@dataclass
class CostMeter:
    """What the run has spent, and whether one more capture fits under --max-usd. A reply is
    priced from the server's price table under the model it names, else under `model`."""

    max_usd: float
    model: str
    spent_usd: float = 0.0
    answered: int = 0  # replies priced, the preflight's included
    done: int = 0  # case captures answered
    in_flight: int = 0
    estimated: int = 0  # deferred replies, which carry no tokens
    tokens_in: int = 0
    cached_tokens_in: int = 0
    tokens_out: int = 0

    @staticmethod
    def price(model: str, tokens_in: int, cached: int, tokens_out: int) -> float:
        return turn_cost_usd(
            model,
            input_tokens=max(tokens_in - cached, 0),  # cached_tokens_in is a part of tokens_in
            output_tokens=tokens_out,
            cache_read_tokens=cached,
        )

    def mean_usd(self) -> float:
        return self.spent_usd / self.answered if self.answered else 0.0

    def fits_one_more(self) -> bool:
        """The captures already in flight count at the mean cost, so the up to
        --concurrency captures running cannot carry the spend past the cap."""
        return self.spent_usd + (self.in_flight + 1) * self.mean_usd() <= self.max_usd

    def record(self, reply: Mapping[str, Any], *, case_capture: bool = True) -> None:
        if reply.get("deferred"):
            # A deferred reply carries no tokens: price it at the mean so far, which the
            # preflight capture (always inline) sets.
            self.estimated += 1
            usd = self.mean_usd()
        else:
            tokens_in = int(reply.get("tokens_in") or 0)
            cached = int(reply.get("cached_tokens_in") or 0)
            tokens_out = int(reply.get("tokens_out") or 0)
            self.tokens_in += tokens_in
            self.cached_tokens_in += cached
            self.tokens_out += tokens_out
            usd = self.price(
                str(reply.get("llm_model") or self.model), tokens_in, cached, tokens_out
            )
        self.spent_usd += usd
        self.answered += 1
        self.done += case_capture

    def cap_reason(self, total: int) -> str:
        return (
            f"cost cap ${self.max_usd:.2f} reached after {self.done}/{total} captures "
            f"(spent ${self.spent_usd:.2f}, {self.in_flight} in flight); raise --max-usd to finish"
        )

    def line(self, wall_s: float) -> str:
        minutes, seconds = divmod(int(wall_s), 60)
        text = (
            f"  {'cost':<17} tokens_in {_si(self.tokens_in)} (cached {_si(self.cached_tokens_in)}) "
            f"tokens_out {_si(self.tokens_out)}  ~${self.spent_usd:.2f} of ${self.max_usd:.2f}  "
            f"wall {minutes}m{seconds:02d}s"
        )
        if self.estimated:
            text += f"  ({self.estimated} deferred captures priced at the mean)"
        return text


@dataclass(frozen=True)
class Plan:
    """Where each case and repeat writes, and the plugin's body of each of its sessions."""

    scopes: dict[tuple[str, int], dict[str, str]]
    bodies: dict[tuple[str, int], list[dict[str, Any]]]


def _capture_input(
    scope: Mapping[str, str],
    client: str,
    session: Mapping[str, Any],
    session_id: str,
    line: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """One capture for capture_body.mjs. A case's `line` is the checkout the plugin's scope
    names (its repository tag) and the line it tags the capture with."""
    return {
        "scope": {**scope, "tags": [line["repo"]]} if line else dict(scope),
        "session_id": session_id,
        "client": client,
        "turns": list(session.get("turns") or ()),
        "before": list(session.get("before") or ()),
        **({"line": dict(line)} if line else {}),
    }


def plan_run(
    fixture: Fixture,
    org: str,
    repeats: int,
    preflight_scope: Mapping[str, str],
    build_bodies: BuildBodies,
) -> tuple[Plan, dict[str, Any]]:
    """Every case's scopes and bodies, and the preflight capture's body, built in one call."""
    scopes: dict[tuple[str, int], dict[str, str]] = {}
    inputs: list[dict[str, Any]] = []
    owners: list[tuple[str, int]] = []
    for repeat in range(repeats):
        for case in fixture.cases:
            namespace = f"bench-capprec-{case.id}-{repeat}-{uuid.uuid4().hex[:8]}"
            scope = {"org": org, "namespace": namespace, "agent": AGENT}
            scopes[(case.id, repeat)] = scope
            # Windows that share a label are one session's, under one session id.
            sids: dict[str, str] = {}
            for session in case.sessions:
                label = str(session.get("session_label") or "")
                sid = sids.setdefault(label, str(uuid.uuid4())) if label else str(uuid.uuid4())
                inputs.append(_capture_input(scope, case.client, session, sid, case.line))
                owners.append((case.id, repeat))
    inputs.append(
        _capture_input(
            preflight_scope, "claude-code", {"turns": PREFLIGHT_TURNS}, str(uuid.uuid4())
        )
    )
    built = build_bodies(inputs)
    if len(built) != len(inputs):
        raise SetupError(
            f"capture-precision: bench/capture_body.mjs built {len(built)} bodies "
            f"for {len(inputs)} captures"
        )
    preflight_body = built.pop()
    if preflight_body is None:
        raise SetupError(
            "capture-precision: the plugin skips the preflight capture; "
            "check bench/capture_body.mjs"
        )
    bodies: dict[tuple[str, int], list[dict[str, Any]]] = {key: [] for key in scopes}
    for owner, body in zip(owners, built, strict=True):
        if body is None:
            raise SetupError(
                f"capture-precision: the plugin skips a session of case {owner[0]} (too few turns, "
                "no user turn or too little text); fix the fixture."
            )
        bodies[owner].append(body)
    return Plan(scopes, bodies), preflight_body


def seed_body(
    case: Case, scope: Mapping[str, str], first_body: Mapping[str, Any]
) -> dict[str, Any]:
    """The case's seed memories as one memory.bulk_set under the capture's agent, in a session
    of their own, tagged like a capture of the same client (its `extra_tags`) with each
    seed's speaker roles."""
    extra_tags = list(first_body.get("extra_tags") or ())
    return {
        **scope,
        "session_id": str(uuid.uuid4()),
        "entries": [
            {
                "memory_key": seed["key"],
                "value": seed["value"],
                "memory_type": seed["memory_type"],
                "tags": [*extra_tags, *seed_role_tags(seed["roles"])],
            }
            for seed in case.seeds
        ],
    }


def capture_request(
    body: Mapping[str, Any], deferred: bool, served_keys: Sequence[str] = ()
) -> dict[str, Any]:
    """The plugin's body as posted: inline unless --deferred, so the reply carries its tokens,
    and past the exact-prompt response cache, so each repeat runs the model again. It counts
    user corrections, and names the keys the session was served, as a plugin that had served
    them sends them."""
    return {
        **body,
        "defer": deferred,
        "llm_cache": False,
        "count_user_corrections": True,
        **({"served_keys": list(served_keys)} if served_keys else {}),
    }


@dataclass
class LiveRun:
    """The state the concurrent case runs share."""

    post: Post
    meter: CostMeter
    slots: asyncio.Semaphore
    total_captures: int
    compact_max_chars: int
    deferred: bool = False
    keep: bool = False
    withheld: str = ""
    tiers: Counter[str] = field(default_factory=Counter)
    adopted: int = 0
    stored: int = 0  # memories listed after the captures, the seeds left out
    # `served: "written"` sessions, and those that sent a listed key beyond the seeds.
    written: int = 0
    written_sent: int = 0
    read_events: bool = False  # the fixture scores user-correction events

    def withhold(self, reason: str) -> None:
        if not self.withheld:
            self.withheld = reason

    async def run_case(
        self, case: Case, repeat: int, scope: dict[str, str], bodies: list[dict[str, Any]]
    ) -> Trial | None:
        async with self.slots:
            if self.withheld:
                return None
            try:
                return await self._run_case(case, repeat, scope, bodies)
            except Exception as e:  # noqa: BLE001 — a failed case withholds the run, which still erases its namespaces
                self.withhold(f"case {case.id} repeat {repeat}: {_error_text(e)}")
                return None

    async def _run_case(
        self, case: Case, repeat: int, scope: dict[str, str], bodies: list[dict[str, Any]]
    ) -> Trial | None:
        remember_bench_namespace(scope["org"], scope["namespace"])
        await register_bench_namespace(
            self.post,
            org=scope["org"],
            namespace=scope["namespace"],
            description=f"capture-precision case {case.id}",
            keep=self.keep,
        )
        if case.seeds:
            await self.post("/v1/memory.bulk_set", seed_body(case, scope, bodies[0]))
        # Every session is served the seeds as a plugin that had served them sends them.
        seeds = [str(seed["key"]) for seed in case.seeds]
        for session, body in zip(case.sessions, bodies, strict=True):
            served = seeds
            if session.get("served") == "written":
                # The session's prompt recall served what the earlier windows wrote.
                written = [m.key for m in await self._list(scope)]
                served = list(dict.fromkeys([*seeds, *written]))
                self.written += 1
                self.written_sent += len(served) > len(seeds)
            reply = await self._capture(body, served)
            if reply is None:
                return None
            self.adopted += int(reply.get("adopted") or 0)
        memories = await self._list(scope)
        self.stored += max(len(memories) - len(case.seeds), 0)
        prefixes = window_prefixes([str(b.get("session_id", "")) for b in bodies])
        if not self.read_events:
            return Trial(case, repeat, memories, prefixes=prefixes)
        events, turns = await self._events(scope)
        return Trial(case, repeat, memories, events, turns, prefixes)

    async def _list(self, scope: Mapping[str, str]) -> tuple[Memory, ...]:
        # memory.list answers every row, also a key two sessions each wrote; a by-key read
        # would answer one of them and hide the other.
        listed = await self.post(
            "/v1/memory.list", {**scope, "user_id": "*", "session_id": "*", "limit": LIST_LIMIT}
        )
        return tuple(Memory.of(e) for e in listed.get("entries") or ())

    async def _events(
        self, scope: Mapping[str, str]
    ) -> tuple[tuple[Mapping[str, Any], ...] | None, int | None]:
        """The user-correction events the case's captures recorded and the user turns they
        examined; (None, None) from a server without the op. A token that does not
        administer the case namespace is answered totals only, which would score no event:
        SetupError."""
        try:
            listed = await self.post(
                "/v1/memory.user_corrections.list",
                {
                    "org": scope["org"],
                    "namespace": scope["namespace"],
                    "scope": "all",
                    "limit": EVENTS_LIMIT,
                    "weeks": EVENTS_WEEKS,
                },
            )
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None, None
            raise
        if listed.get("shown") != "all":
            raise SetupError(
                "capture-precision: memory.user_corrections.list answered totals only; "
                "the bench token must administer the case namespaces"
            )
        return tuple(listed.get("events") or ()), int(listed.get("turns") or 0)

    async def _capture(
        self, body: dict[str, Any], served: Sequence[str] = ()
    ) -> dict[str, Any] | None:
        """Post one session's body; None when the run is withheld before it starts."""
        if self.withheld:
            return None
        if not self.meter.fits_one_more():
            self.withhold(self.meter.cap_reason(self.total_captures))
            return None
        self.tiers[context_tier(body, self.compact_max_chars)] += 1
        self.meter.in_flight += 1
        try:
            reply: dict[str, Any] = await self.post(
                "/v1/memory.set_from_messages", capture_request(body, self.deferred, served)
            )
            if reply.get("deferred"):
                await self._wait_for_batch(body, str(reply.get("queue_id", "")))
        finally:
            self.meter.in_flight -= 1
        errors = reply.get("pipeline_errors") or []
        if errors:
            raise CaptureError(f"pipeline error: {errors[0]}")
        self.meter.record(reply)
        return reply

    async def _wait_for_batch(self, body: Mapping[str, Any], queue_id: str) -> None:
        """Poll a deferred capture's batch until it is done; CaptureError when it failed, the
        server does not know it, or it is still not done after DEFERRED_WAIT_S."""
        deadline = time.monotonic() + DEFERRED_WAIT_S
        while True:
            status = await self.post(
                "/v1/memory.extraction_status_mine",
                {"org": body["org"], "namespace": body["namespace"], "queue_ids": [queue_id]},
            )
            batches = status.get("batches") or []
            if not batches:
                raise CaptureError(
                    f"deferred batch {queue_id} unknown to memory.extraction_status_mine"
                )
            state = str(batches[0].get("status", ""))
            if state == "done":
                return
            if state == "failed":
                raise CaptureError(
                    f"deferred batch {queue_id} failed: {batches[0].get('last_error', '')}"
                )
            if time.monotonic() >= deadline:
                raise CaptureError(
                    f"deferred batch {queue_id} still {state} after {DEFERRED_WAIT_S:g}s"
                )
            await asyncio.sleep(DEFERRED_POLL_S)

    def tiers_line(self) -> str:
        total = sum(self.tiers.values())
        detail = (
            f"long {self.tiers['long']}/{total} captures  compact {self.tiers['compact']}/{total}"
        )
        return f"  {'tiers':<17} {detail}"


async def _health(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
    try:
        r = await client.get(f"{url}/v1/health", timeout=HEALTH_TIMEOUT_S)
    except httpx.HTTPError as e:
        raise SetupError(MSG_HEALTH.format(url=url, answer=_error_text(e))) from e
    if r.status_code != 200:
        raise SetupError(MSG_HEALTH.format(url=url, answer=r.status_code))
    try:
        health: dict[str, Any] = r.json()
    except ValueError as e:
        answer = f"non-JSON body ({_error_text(e)})"
        raise SetupError(MSG_HEALTH.format(url=url, answer=answer)) from e
    return health


def check_server(
    url: str, health: Mapping[str, Any], read_settings: ReadSettings
) -> dict[str, Any]:
    """The preflight checks that need no write, in order; the server's settings."""
    if health.get("fake_llm"):
        raise SetupError(MSG_FAKE_LLM.format(url=url))
    try:
        settings = read_settings()
    except Exception as e:  # re-raised: an unreadable env file is a setup error, not a miss
        raise SetupError(MSG_SETTINGS.format(error=_error_text(e))) from e
    env = f"{settings.get('llm_provider')}/{settings.get('llm_model')}"
    served = f"{health.get('llm_provider')}/{health.get('llm_model')}"
    if env != served:
        raise SetupError(MSG_ENV_MISMATCH.format(env=env, url=url, served=served))
    if not settings.get("memory_conflict_resolver_enabled"):
        raise SetupError(MSG_RESOLVER_OFF)
    return settings


async def preflight_capture(
    post: Post, url: str, org: str, scope: Mapping[str, str], body: Mapping[str, Any]
) -> dict[str, Any]:
    """The canned capture in a throwaway namespace: the token, the extraction and its tokens."""
    remember_bench_namespace(org, scope["namespace"])
    await register_bench_namespace(
        post, org=org, namespace=scope["namespace"], description="capture-precision preflight"
    )
    try:
        reply: dict[str, Any] = await post(
            "/v1/memory.set_from_messages", capture_request(body, False)
        )
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        if status in (401, 403):
            raise SetupError(MSG_TOKEN.format(url=url, status=status, org=org)) from e
        raise SetupError(MSG_PREFLIGHT_FAILED.format(error=_error_text(e))) from e
    except httpx.HTTPError as e:
        raise SetupError(MSG_PREFLIGHT_FAILED.format(error=_error_text(e))) from e
    errors = reply.get("pipeline_errors") or []
    if errors:
        raise SetupError(MSG_PREFLIGHT_FAILED.format(error=str(errors[0])[:SHOWN_CHARS]))
    if not int(reply.get("tokens_in") or 0):
        raise SetupError(MSG_NO_TOKENS)
    return reply


def server_line(
    url: str, health: Mapping[str, Any], extraction_model: str, settings: Mapping[str, Any]
) -> str:
    """The instrument the run measured: two runs compare only when this line matches."""
    resolver = "on" if settings.get("memory_conflict_resolver_enabled") else "off"
    return (
        f"  {'server':<17} {url}  llm {health.get('llm_provider')}/{health.get('llm_model')}  "
        f"extraction {extraction_model}  verify {settings.get('memory_extract_verify_models')}  "
        f"resolver {resolver}"
    )


def _make_post(client: httpx.AsyncClient, url: str, token: str) -> Post:
    async def post(path: str, body: dict[str, Any]) -> Any:
        return await apost_json(client, url + path, body, token=token, timeout_s=CAPTURE_TIMEOUT_S)

    return post


async def run_live(
    args: argparse.Namespace,
    fixture: Fixture,
    *,
    transport: httpx.AsyncBaseTransport | None,
    build_bodies: BuildBodies,
    read_settings: ReadSettings,
) -> int:
    started = time.monotonic()
    url = args.base_url.rstrip("/")
    if not os.environ.get("LOOM_ENV_FILE"):
        raise SetupError(MSG_ENV_UNSET.format(url=url))
    async with httpx.AsyncClient(transport=transport) as client:
        health = await _health(client, url)
        settings = check_server(url, health, read_settings)
        model = str(health.get("llm_model") or "")
        if not is_priced_for(model, embedding=False):
            raise SetupError(MSG_UNPRICED.format(model=model))
        post = _make_post(client, url, args.token)
        preflight_scope = {
            "org": args.org,
            "namespace": f"bench-capprec-preflight-{uuid.uuid4().hex[:8]}",
            "agent": AGENT,
        }
        plan, preflight_body = plan_run(
            fixture, args.org, args.repeats, preflight_scope, build_bodies
        )
        meter = CostMeter(args.max_usd, model)
        run = LiveRun(
            post=post,
            meter=meter,
            slots=asyncio.Semaphore(max(1, args.concurrency)),
            total_captures=fixture.captures * args.repeats,
            compact_max_chars=int(settings.get("memory_extract_compact_prompt_max_chars", 0)),
            deferred=args.deferred,
            keep=args.keep_namespaces,
            read_events=fixture.counts_corrections,
        )
        async with erase_on_exit(post, org=args.org, keep=args.keep_namespaces):
            preflight = await preflight_capture(
                post, url, args.org, preflight_scope, preflight_body
            )
            # The extraction may run on a model of its own: one the table cannot price would
            # count at $0 against the cap.
            extraction = str(preflight.get("llm_model") or "")
            if extraction and not is_priced_for(extraction, embedding=False):
                raise SetupError(MSG_UNPRICED.format(model=extraction))
            meter.record(preflight, case_capture=False)
            runs = [
                run.run_case(case, r, plan.scopes[(case.id, r)], plan.bodies[(case.id, r)])
                for r in range(args.repeats)
                for case in fixture.cases
            ]
            trials = [t for t in await asyncio.gather(*runs) if t is not None]
    head = [
        header_line(fixture, args.repeats),
        server_line(url, health, str(preflight.get("llm_model", "")), settings),
        run.tiers_line(),
    ]
    cost = meter.line(time.monotonic() - started)
    if run.withheld:
        for text in [*head, f"  {'withheld':<17} {run.withheld}", cost, f"exit {EXIT_WITHHELD}"]:
            print(text)
        return EXIT_WITHHELD
    per_capture = run.stored / meter.done if meter.done else 0.0
    written = [f"  {'served_written':<17} {run.written_sent}/{run.written}"] if run.written else []
    tail = [
        f"  {'replies':<17} adopted={run.adopted}  memories_per_capture {per_capture:.1f}",
        *written,
        f"  {'health':<17} 0 failed captures, withheld none",
        cost,
    ]
    return score_and_report(fixture, trials, args.repeats, head, tail, args.out)


async def run(
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    build_bodies: BuildBodies = node_bodies,
    read_settings: ReadSettings = server_settings,
) -> int:
    """The whole bench; its exit code. `transport`, `build_bodies` and `read_settings` are the
    seams the unit tests replace (the server, Node and the env file)."""
    try:
        fixture = load_fixture(Path(args.fixture))
        if args.compare:
            return compare_files(args, fixture)
        if args.dry:
            trials, repeats = dry_trials(fixture, Path(args.dry))
            head = [
                header_line(fixture, repeats),
                f"  {'server':<17} dry run: {args.dry} scored offline",
            ]
            return score_and_report(fixture, trials, repeats, head, [], args.out)
        return await run_live(
            args,
            fixture,
            transport=transport,
            build_bodies=build_bodies,
            read_settings=read_settings,
        )
    except SetupError as e:
        print(e)
        return EXIT_SETUP


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--base-url", default="http://localhost:7777")
    p.add_argument("--token", default=os.environ.get("LOOM_TOKEN", ""), help="default: $LOOM_TOKEN")
    p.add_argument("--org", default="dev")
    p.add_argument("--fixture", default=str(FIXTURE))
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--concurrency", type=int, default=8, help="cases run at once")
    p.add_argument("--deferred", action="store_true", help="post defer=true and poll each batch")
    p.add_argument("--max-usd", type=float, default=6.0, help="stop before the spend passes this")
    p.add_argument(
        "--keep-namespaces", action="store_true", help="leave the case namespaces in place"
    )
    p.add_argument(
        "--dry", default="", metavar="SCRIPTED.json", help="score scripted memories offline"
    )
    p.add_argument("--out", default="", metavar="CSV", help="one row per item per repeat")
    p.add_argument(
        "--compare",
        nargs=2,
        default=None,
        metavar=("BEFORE_CSV", "AFTER_CSV"),
        help="pair two runs' --out files item by item; starts no server",
    )
    p.add_argument(
        "--aa", default="", metavar="CSV", help="with --compare: a second run of the before build"
    )
    args = p.parse_args(argv)
    if args.aa and not args.compare:
        p.error("--aa needs --compare")
    # run() returns the comparison first, so either flag would be dropped without a word.
    if args.compare and (args.dry or args.out):
        p.error("--compare scores no run: it takes no --dry or --out")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
