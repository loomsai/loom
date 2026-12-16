"""A last look at a coding capture before it is stored.

The rules in `durable_facts` catch the shapes a session's junk takes by
construction: a status line, a tool's answer restated, a housekeeping step.
What is left needs judgment — a fact that restates the session's own
activity in words no rule knows, a paraphrase of another fact in the same
capture, an earlier state a later fact replaces, a garbled attribute, a
claim an earlier session already stored. One batched call per capture, per
verifier model, answers five things for the whole list: keep or drop each
fact, which facts state the same claim (and which member is the most
complete), which earlier fact a later one replaces, which facts a stored
memory already states, and which facts are a user's decision of a stored idea
nobody decided (Part D): the pipeline adopts that idea with the fact
(`pipeline._route_decides`).

A fact is dropped as non-durable only when EVERY verifier model says drop:
models disagree on the boundary (a second judge disagreed with the labelled
eval on 73 of its 77 stored-junk rows), and a lost real fact costs more than
a stored junk one. Same-claim groups and replacements come from the primary
(first) model: its folds were checked equal on the eval. Restatements and
decisions of a stored memory come from it too, and it alone is shown them. Every failure —
an error, a timeout, an unparseable answer — keeps every fact.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from server.memory.domain import fact_scope
from server.memory.domain.extraction_prompts import (
    DURABILITY_VERIFIER_PROMPT_VERSION as VERIFIER_PROMPT_VERSION,
)
from server.memory.domain.extraction_prompts import (
    DURABILITY_VERIFIER_SESSION_PROMPT as VERIFIER_SESSION_PROMPT,
)
from server.memory.domain.extraction_prompts import (
    DURABILITY_VERIFIER_SYSTEM_PROMPT as VERIFIER_SYSTEM_PROMPT,
)
from server.memory.domain.prompt_fence import FENCE_NOTE, fence, new_nonce
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)
__all__ = [
    "VERIFIER_PROMPT_VERSION",
    "VERIFIER_SESSION_PROMPT",
    "VERIFIER_SYSTEM_PROMPT",
    "Decides",
    "VerifyResult",
    "decide",
    "parse_verdicts",
    "verify",
]


@dataclass
class Verdicts:
    """One model's answer over one slice, by fact position in the slice."""

    drop: dict[int, str] = field(default_factory=dict)
    folds: dict[int, int] = field(default_factory=dict)  # member -> kept rep
    stored: dict[int, int] = field(default_factory=dict)  # fact -> the stored one it restates
    # fact -> the stored undecided ones its user turn decides (Part D), as listed
    decides: dict[int, list[int]] = field(default_factory=dict)
    ok: bool = False
    tokens_in: int = 0
    tokens_out: int = 0


def _fact_value(fact: dict[str, Any]) -> str:
    v = fact.get("value")
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)


# What the verifier is told about the capture. Values alone make a looked-up fact ("The
# fix is #4512, merged into 2.3.1") indistinguishable from a durable one; the
# goal and what the session's lookups returned are what mark it as a restatement.
CONTEXT_GOAL_CHARS = 300
CONTEXT_LOOKUP_CHARS = 240
CONTEXT_LOOKUPS_MAX = 6


@dataclass
class CaptureContext:
    """What the session was for, and what its lookups returned."""

    goal: str = ""
    lookups: list[str] = field(default_factory=list)


def capture_context(
    messages: list[dict[str, Any]] | None, session_values: list[str] | None
) -> CaptureContext:
    """The first user message as the goal, and up to CONTEXT_LOOKUPS_MAX
    tool results, each clipped — the verifier's view of the session."""
    goal = ""
    for m in messages or []:
        if str(m.get("role") or "") == "user":
            goal = " ".join(str(m.get("content") or "").split())[:CONTEXT_GOAL_CHARS]
            break
    lookups = [
        " ".join(str(v).split())[:CONTEXT_LOOKUP_CHARS]
        for v in (session_values or [])
        if str(v).strip()
    ][:CONTEXT_LOOKUPS_MAX]
    return CaptureContext(goal=goal, lookups=lookups)


def _role(fact: dict[str, Any]) -> str:
    """The speaker mark, `[user] `, `[assistant] ` or `[mixed] ` (it cites a turn of
    each), then `[proposed] ` for an option nobody decided: Part A keeps such a fact, and
    Part D reads who spoke."""
    role = str(fact.get("source_role") or "")
    if not role:
        for t in fact.get("tags") or []:
            if str(t).startswith("source_role:"):
                role = str(t).split(":", 1)[1]
                break
    mark = f"[{role}] " if role else ""
    return mark + ("[proposed] " if fact.get("stage") == "proposed" else "")


def _scope_of(fact: dict[str, Any]) -> str:
    """The extractor's scope label: "session", "branch", or "" (everywhere)."""
    return str(fact.get("scope") or "")


def _scope_mark(fact: dict[str, Any]) -> str:
    """`[this session only] ` or `[this branch only] ` for a scoped fact: Part A keeps an
    instruction limited to the rest of the session or branch."""
    return fact_scope.scope_mark(_scope_of(fact))


def _key(fact: dict[str, Any]) -> str:
    key = str(fact.get("key") or fact.get("memory_key") or "")
    return f"({key}) " if key else ""


def _stored_block(stored: list[str], undecided: frozenset[int] = frozenset()) -> str:
    """The stored memories a fact may restate, each fenced under its `S<n>` label:
    their text was written by agents and is read here as data. The `undecided` ones
    are named on a line after the fences: a fence label keeps only a narrow character
    set, and a mark inside the fenced text is data the stored value could forge."""
    if not stored:
        return ""
    values = [" ".join(v.split()) for v in stored]
    nonce = new_nonce("verify", *values)
    shown = "\n".join(fence(f"S{i}", v, nonce) for i, v in enumerate(values))
    if undecided:
        named = ", ".join(f"S{i}" for i in sorted(undecided))
        shown += f"\nUndecided (floated earlier, decided by no one): {named}"
    return f"Facts already stored in the memory:\n{shown}\n\n"


def _user_prompt(
    facts: list[dict[str, Any]],
    context: CaptureContext | None = None,
    stored: list[str] | None = None,
    undecided: frozenset[int] = frozenset(),
) -> str:
    lines = "\n".join(
        f"{i}. {_role(f)}{_scope_mark(f)}{_key(f)}{' '.join(_fact_value(f).split())}"
        for i, f in enumerate(facts)
    )
    head = ""
    if context is not None and (context.goal or context.lookups):
        parts = []
        if context.goal:
            parts.append(f"Session goal (the user's first message): {context.goal}")
        if context.lookups:
            shown = "\n".join(f"- {v}" for v in context.lookups)
            parts.append(f"What the session's tools and lookups returned (clipped):\n{shown}")
        head = "\n\n".join(parts) + "\n\n"
    head += _stored_block(stored or [], undecided)
    return f"{head}Facts extracted from one coding session:\n{lines}\n\nReturn the JSON object now."


def _int(x: Any, n: int) -> int | None:
    try:
        i = int(x)
    except (TypeError, ValueError):
        return None
    return i if 0 <= i < n else None


def _stored_listings(rows: Any, n: int, n_stored: int) -> Iterator[tuple[int, int]]:
    """(fact, stored fact) for each readable entry of a "stored" or "decides" list."""
    if not isinstance(rows, list):
        return
    for r in rows:
        if not isinstance(r, dict):
            continue
        s = r.get("s")  # "S2" names stored fact 2; no extracted fact has such a label
        i, at = _int(r.get("i"), n), _int(s.lstrip("Ss") if isinstance(s, str) else s, n_stored)
        if i is not None and at is not None:
            yield i, at


def parse_verdicts(text: str, n: int, n_stored: int = 0) -> Verdicts:
    """Read a verifier answer for `n` facts shown beside `n_stored` stored ones.
    Anything unreadable is an empty, not-ok answer — the caller keeps every fact."""
    out = Verdicts()
    a, b = (text or "").find("{"), (text or "").rfind("}")
    if a < 0 or b <= a:
        return out
    try:
        payload = json.loads(text[a : b + 1])
    except (json.JSONDecodeError, ValueError):
        return out
    if not isinstance(payload, dict) or not isinstance(payload.get("verdicts"), list):
        return out
    for v in payload["verdicts"]:
        if not isinstance(v, dict) or v.get("keep") is not False:
            continue
        i = _int(v.get("i"), n)
        if i is not None:
            out.drop[i] = str(v.get("why") or "")[:120]
    for g in payload.get("same_claim") or []:
        if not isinstance(g, dict):
            continue
        members = {m for m in (_int(x, n) for x in g.get("members") or []) if m is not None}
        best = _int(g.get("best"), n)
        if best is None or best not in members or len(members) < 2:
            continue
        for m in members - {best}:
            out.folds.setdefault(m, best)
    for p in payload.get("superseded") or []:
        if not isinstance(p, dict):
            continue
        old, new = _int(p.get("old"), n), _int(p.get("new"), n)
        if old is not None and new is not None and old != new:
            out.folds.setdefault(old, new)
    for i, at in _stored_listings(payload.get("stored"), n, n_stored):
        out.stored.setdefault(i, at)
    # Every stored fact a fact is listed against: this answer never sees the fact's own
    # nearest rows, so `verify` picks the one to adopt.
    for i, at in _stored_listings(payload.get("decides"), n, n_stored):
        listed = out.decides.setdefault(i, [])
        if at not in listed:
            listed.append(at)
    out.ok = True
    return out


def _resolve_rep(i: int, folds: dict[int, int]) -> int | None:
    """Follow member -> rep links to the fact that stays; None on a cycle."""
    seen = {i}
    while i in folds:
        i = folds[i]
        if i in seen:
            return None
        seen.add(i)
    return i


def decide(n: int, answers: list[Verdicts]) -> dict[int, tuple[str, int | None]]:
    """Which of `n` facts to drop: {position: (reason, rep_or_None)}.

    Non-durable when every model answered and every model says drop; folded
    into the primary model's representative when that fact itself stays."""
    if not answers or not answers[0].ok:
        return {}
    out: dict[int, tuple[str, int | None]] = {}
    if all(a.ok for a in answers):
        for i in range(n):
            if all(i in a.drop for a in answers):
                out[i] = ("non_durable: " + answers[0].drop[i], None)
    primary = answers[0]
    for m in primary.folds:
        if m in out:
            continue
        rep = _resolve_rep(m, primary.folds)
        if rep is not None and rep != m and rep not in out:
            out[m] = ("same_claim", rep)
    return out


async def _ask(
    client: Any,
    facts: list[dict[str, Any]],
    timeout_s: float,
    context: CaptureContext | None,
    system: str,
    stored: list[str] | None = None,
    undecided: frozenset[int] = frozenset(),
) -> Verdicts:
    try:
        result = await asyncio.wait_for(
            client.complete(
                # The note that says what the markers mean, only when something is fenced.
                system=system + (f"\n\n{FENCE_NOTE}" if stored else ""),
                user=_user_prompt(facts, context, stored, undecided),
                max_tokens=90 * len(facts) + 400,
                response_format={"type": "json_object"},
            ),
            timeout=timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 — fail open: keep every fact
        degradations.partial("memory.set_from_messages", "durability_unverified", exc)
        log.warning("durability verifier call failed (%s); keeping all facts", type(exc).__name__)
        return Verdicts()
    v = parse_verdicts(getattr(result, "text", "") or "", len(facts), len(stored or []))
    v.tokens_in = int(getattr(result, "tokens_in", 0) or 0)
    v.tokens_out = int(getattr(result, "tokens_out", 0) or 0)
    return v


# The reason on a fact dropped because a stored memory already states it.
ALREADY_STORED = "already_stored"


def _part_d(
    primary: Verdicts, drops: dict[int, tuple[str, int | None]]
) -> tuple[dict[int, list[int]], set[int], dict[int, int]]:
    """The primary's Part D listings by fact, each folded fact's moved to the fact that
    carries its claim; the facts that inherited one; and the folded facts `decide` left
    standing, {member: the fact that carries its claim}."""
    if not primary.ok:
        return {}, set(), {}
    part_d = dict(primary.decides)
    inherited: set[int] = set()
    # A fact Part B folds that is not written never adopts, whether or not Part A also
    # dropped it: `decide` records a fact both dropped and folded as non-durable with no
    # representative (`if m in out: continue`), so the move reads the folds themselves.
    for m in [m for m in primary.folds if m in part_d and m in drops]:
        rep = _resolve_rep(m, primary.folds)
        if rep is None:  # a cycle: `decide` records no fold either
            continue
        listing = part_d.pop(m)
        if rep not in part_d:  # a representative listed under D keeps its own listing
            part_d[rep] = listing
            inherited.add(rep)
    # Members `decide` leaves standing only because Part A dropped the fact that carries
    # their claim (`rep not in out`). Part D can still route that fact to adoption;
    # `pipeline._route_decides` folds the member when it adopts.
    standing = {
        m: rep
        for m in primary.folds
        if m not in drops and (rep := _resolve_rep(m, primary.folds)) is not None and rep in drops
    }
    return part_d, inherited, standing


def _plain(
    f: dict[str, Any],
    drop: tuple[str, int | None] | None,
    chunk: list[dict[str, Any]],
    stored_at: tuple[str, str] | None,
) -> dict[str, Any] | None:
    """What a fact gets without Part D: None when it is kept, else its dropped copy with
    `_verify` and, for a fold, `_duplicate_of` (the key of the fact that carries its
    claim) or, for a restatement, `_stored` (the stored memory's id)."""
    if drop is not None:
        reason, rep = drop
        g = dict(f, _verify=reason)
        if rep is not None:
            rf = chunk[rep]
            g["_duplicate_of"] = str(rf.get("key") or rf.get("memory_key") or "")
        return g
    if stored_at is not None:
        return dict(f, _verify=ALREADY_STORED, _stored=stored_at[0])
    return None


@dataclass
class Decides:
    """A fact routed to a stored undecided memory; the pipeline decides whether it
    adopts that memory (`pipeline._route_decides`)."""

    fact: dict[str, Any]
    memory_id: str
    inherited: bool  # its listing came from a fact Part B folded into it
    fallback: dict[str, Any] | None  # `_plain`'s verdict, taken when it does not adopt; None = kept


@dataclass
class VerifyResult:
    kept: list[dict[str, Any]]
    dropped: list[dict[str, Any]]
    tokens_in: int = 0
    tokens_out: int = 0
    answered: bool = False
    # Facts in neither `kept` nor `dropped`: each a candidate to adopt a stored idea.
    decides: list[Decides] = field(default_factory=list)
    # (member, representative): a fact Part A kept whose claim Part B gives to a fact
    # Part A dropped. The same dict objects the slice holds, matched by identity.
    standing: list[tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=list)


async def verify(
    facts: list[dict[str, Any]],
    clients: list[Any],
    *,
    timeout_s: float = 45.0,
    context: CaptureContext | None = None,
    session_capture: bool = False,
    stored: list[list[tuple[str, str]]] | None = None,
    undecided_ids: frozenset[str] = frozenset(),
) -> VerifyResult:
    """Judge `facts` with every client in `clients` (the first is primary).
    A dropped fact carries `_verify` (the reason) and, when folded,
    `_duplicate_of` (the key of the fact that carries its claim). A plugin's
    `session_capture` is also judged by the codebase rules. `stored` holds,
    for each fact, the `(memory id, text)` of the stored memories nearest it; a fact
    the primary lists against one of them is dropped with `_stored`, that memory's id,
    unless an earlier kept fact has its key. `undecided_ids`: the memory ids among
    `stored` that read undecided; a fact listed against one of its own (Part D, or
    Part C for a kept fact) lands in `decides` with the nearest such row."""
    if len(facts) < 1 or not clients:
        return VerifyResult(kept=list(facts), dropped=[])
    system = VERIFIER_SESSION_PROMPT if session_capture else VERIFIER_SYSTEM_PROMPT
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    decides: list[Decides] = []
    standing: list[tuple[dict[str, Any], dict[str, Any]]] = []
    t_in = t_out = 0
    answered = False
    size = settings.memory_durability_verifier_max_facts_per_call
    for start in range(0, len(facts), size):
        chunk = facts[start : start + size]
        # The stored memories nearest this slice's facts, each once, for the primary alone.
        own = (stored or [])[start : start + size]
        near = list(dict.fromkeys(m for of_fact in own for m in of_fact))
        texts = [text for _, text in near]
        undecided_idx = frozenset(n for n, (mid, _) in enumerate(near) if mid in undecided_ids)
        answers = list(
            await asyncio.gather(
                *(
                    _ask(c, chunk, timeout_s, context, system, texts, undecided_idx)
                    if n == 0
                    else _ask(c, chunk, timeout_s, context, system)
                    for n, c in enumerate(clients)
                )
            )
        )
        t_in += sum(a.tokens_in for a in answers)
        t_out += sum(a.tokens_out for a in answers)
        answered = answered or answers[0].ok
        drops = decide(len(chunk), answers)
        # No fold crosses scope labels: "skip the tests this time" never retires "always
        # run the tests", nor the other way round.
        drops = {
            i: d
            for i, d in drops.items()
            if d[1] is None or _scope_of(chunk[d[1]]) == _scope_of(chunk[i])
        }
        restated = answers[0].stored if answers[0].ok else {}
        part_d, inherited, standing_at = _part_d(answers[0], drops)
        standing += [(chunk[m], chunk[rep]) for m, rep in standing_at.items()]
        for i, f in enumerate(chunk):
            key = str(f.get("key") or "").strip()
            # A member standing for this fact does not contest it: if this fact adopts,
            # `pipeline._route_decides` folds the member.
            waived = {id(chunk[m]) for m, rep in standing_at.items() if rep == i}
            contested = key and any(
                str(k.get("key") or "").strip() == key and id(k) not in waived for k in kept
            )
            at = restated.get(i)
            # Part C: a listing counts only for a memory read for that fact, and not while
            # an earlier kept fact has its key (the write decides between a key's facts).
            stored_at = (
                near[at] if at is not None and near[at] in own[i] and not contested else None
            )
            plain = _plain(f, drops.get(i), chunk, stored_at)  # the verdict without Part D
            # Part D wins over a non-durable drop: a user's decision of an earlier idea is no
            # narration of this session. A folded fact's listing is its representative's
            # (moved by `_part_d`). A Part C listing on an undecided row counts only for a
            # kept fact.
            listed = part_d.get(i) or ([at] if at is not None and i not in drops else [])
            ideas = {near[t] for t in listed if t in undecided_idx}
            # One target per fact, the nearest listed idea, whatever order the model listed.
            target = next((m for m in own[i] if m in ideas), None) if ideas else None
            if target is not None and not contested:  # `pipeline._route_decides` decides
                decides.append(Decides(f, target[0], inherited=i in inherited, fallback=plain))
            elif plain is None:
                kept.append(f)
            else:
                dropped.append(plain)
    return VerifyResult(
        kept=kept,
        dropped=dropped,
        tokens_in=t_in,
        tokens_out=t_out,
        answered=answered,
        decides=decides,
        standing=standing,
    )
