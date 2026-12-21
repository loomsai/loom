"""The model step of an `assist` pass, and the opinions `curator.status` serves.

After a pass counted its sections, the step asks the deployment's model whether each
pending proposal fits the namespace's guide: one call a proposal, answered with a
verdict and a reason from two closed sets (`curator_prompts`). The pass stores the
answers in its row. An opinion changes no advice, no count and no decision, and no
other code reads one: `curator.status` shows it beside the proposal.

What a model is sent: the guide and the text of one pending proposal of the namespace's
shared scope that is not marked `high`, cut in the statement that reads it, each inside
a fence. A text that reads as `high` is not sent, whatever its row is marked. Before
every call the namespace's mode, the org's model switch and the curator's share of the
namespace's daily cost cap are read again, and one that cannot be read sends nothing.

A stored opinion holds the proposal's id, a keyed hash of its content hash, the two
codes and the guide's revision: no value and no word the model wrote. A proposal the
step took up and has no opinion on is stored by the same id, hash and revision, and
the next pass takes it up after the others.

A stored request for opinions runs the same step for the proposals its row names, and
its row holds the answers as a pass's row does. A named proposal is asked about while
it holds the content the request was filed on and no row stores an opinion on it at
this revision of the guide. The step and `curator.status` read a namespace's newest
pass rows and its newest request rows, each range under its own bound
(docs/architecture/curator.md).

`curator.status` also counts, from the same rows, the decisions a person made against
a stored opinion (`overridden`): an acceptance of what the model said does not fit, or
a rejection of what it said fits. The count compares ids, hashes, times and codes in
the server, and nothing of a decision or an opinion is served with it.
"""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import hmac
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.core.ch import own_write_reads
from server.core.naming import is_reserved_name
from server.llm import client as llm_client
from server.llm import customer
from server.llm.json_text import strip_code_fence
from server.memory.api.models_curator import (
    CuratorCode,
    CuratorOpinion,
    CuratorOpinions,
    CuratorWithheldOpinion,
)
from server.memory.app import curator_gates as gates
from server.memory.domain import curator as codes
from server.memory.domain.curator_prompts import (
    EVIDENCE_CHANGED,
    OPINION_SYSTEM,
    PROMPT_VERSION,
    PROPOSAL_CHANGED,
    REASON_TITLES,
    VERDICT_TITLES,
    WITHHELD_TITLES,
    opinion_user,
    parse_opinion,
)
from server.memory.domain.prompt_fence import new_nonce
from server.memory.domain.sensitivity import reads_high
from server.memory.store import curator as store
from server.observability import capture_consent, cost_accumulator, genai
from server.observability.events import get_emitter
from server.settings import settings
from server.settings.budgets import llm_max_tokens
from server.tasks.app import run
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    is_request_run_id,
    pass_started_s,
    request_filed_s,
)
from server.workers import pass_context
from server.workers.cost_event import emit_worker_cost_event_for

# What the step's calls are recorded under: the spend the cap share is read against.
OPERATION = gates.OPERATION


@dataclass(slots=True)
class ModelWork:
    """What the model step of one pass did, as the pass row stores it."""

    # How the model work ended: a `MODEL_` code.
    code: str = codes.MODEL_NOT_CALLED
    llm_calls: int = 0
    spend_usd: float = 0.0
    # Each opinion as stored: `memory_id`, `hash_prefix`, `verdict`, `reason`,
    # `guide_revision`.
    opinions: list[dict[str, Any]] = field(default_factory=list)
    # Each proposal the step took up and has no opinion on, as stored: `memory_id`,
    # `hash_prefix`, `guide_revision`.
    unanswered: list[dict[str, Any]] = field(default_factory=list)
    # The namespace's mode was no longer `assist` before a call.
    mode_changed: bool = False
    # A call's model has no price, so `spend_usd` is not what the calls cost.
    unpriced: bool = False

    def metadata(self) -> dict[str, Any]:
        """The keys the step adds to its pass row's metadata."""
        return {
            "prompt_version": PROMPT_VERSION,
            "model": self.code,
            "llm_calls": self.llm_calls,
            "spend_usd": round(self.spend_usd, 6),
            "opinions": self.opinions,
            "unanswered": self.unanswered,
        }


@dataclass(frozen=True, slots=True)
class _Stored:
    """One opinion a pass row holds, with the prompt version of its pass."""

    memory_id: str
    hash_prefix: str
    verdict: str
    reason: str
    guide_revision: int
    prompt_version: int


def hash_prefix(content_sha256: str) -> str:
    """What an opinion stores of the content it answers: the first 16 hex digits of a
    hash of the proposal's content hash, keyed with the root secret. Every viewer of the
    namespace reads the pass row, and the row outlives the proposal: a reader without
    the key cannot test a guessed value against the prefix as against a plain hash."""
    key = hashlib.sha256(b"loom.curator-opinion:" + str(settings.jwt_secret).encode()).digest()
    return hmac.new(key, content_sha256.encode(), hashlib.sha256).hexdigest()[:16]


def _opinions_of(metadata: Mapping[str, Any]) -> list[_Stored]:
    """The opinions a pass row's metadata holds. An entry of another shape, or with a
    code outside the closed sets, reads as not there."""
    version, listed = metadata.get("prompt_version"), metadata.get("opinions")
    out: list[_Stored] = []
    for entry in listed if isinstance(listed, list) else ():
        if not isinstance(entry, Mapping):
            continue
        memory_id, prefix, verdict, reason, revision = (
            entry.get(k)
            for k in ("memory_id", "hash_prefix", "verdict", "reason", "guide_revision")
        )
        if (
            isinstance(memory_id, str)
            and isinstance(prefix, str)
            and isinstance(verdict, str)
            and isinstance(reason, str)
            and verdict in VERDICT_TITLES
            and reason in REASON_TITLES
            and type(revision) is int
        ):
            stored = version if type(version) is int else 0
            out.append(_Stored(memory_id, prefix, verdict, reason, revision, stored))
    return out


def _unanswered_of(metadata: Mapping[str, Any]) -> list[tuple[str, str, int]]:
    """The proposals a pass row says it took up without an opinion, each as its id, its
    hash prefix and the guide's revision. An entry of another shape reads as not there."""
    listed = metadata.get("unanswered")
    out: list[tuple[str, str, int]] = []
    for entry in listed if isinstance(listed, list) else ():
        if not isinstance(entry, Mapping):
            continue
        memory_id, prefix, revision = (
            entry.get(k) for k in ("memory_id", "hash_prefix", "guide_revision")
        )
        if isinstance(memory_id, str) and isinstance(prefix, str) and type(revision) is int:
            out.append((memory_id, prefix, revision))
    return out


def answered(metadata: Mapping[str, Any]) -> int:
    """The opinions a pass row's or a request row's metadata stores."""
    return len(_opinions_of(metadata))


def _written_s(row: Mapping[str, Any]) -> tuple[int, bool]:
    """Where a row of the lookback sorts: the second its id names, and whether it is a
    request's, which goes before a pass of the same second."""
    run_id = str(row["run_id"])
    if is_request_run_id(run_id):
        return request_filed_s(run_id), True
    return pass_started_s(run_id), False


@dataclass(frozen=True, slots=True)
class Lookback:
    """One read of a namespace's lookback."""

    # Each row as the second it started and its metadata, the newest row first.
    rows: tuple[tuple[int, dict[str, Any]], ...] = ()
    # The second the rows are whole from. A range that returned as many rows as its
    # bound has older rows that were not read: the start of its oldest row, the later
    # of the two when both ranges did. Else the start of the oldest row read. None
    # when no row was read.
    whole_from_s: int | None = None


async def read_lookback(org: str, namespace: str) -> Lookback:
    """The namespace's last `OPINION_LOOKBACK_ROWS` passes and its last
    `REQUEST_LOOKBACK_ROWS` requests for opinions, the newest row first. Each range has
    its own bound, so requests push no pass out of the read. The rows are read through
    the statement every read of a pass uses and the one every read of a request uses,
    so an opinion planted under an id of either shape is never read."""
    passes, requests = await asyncio.gather(
        run.pass_rows(org, [namespace], 0, codes.OPINION_LOOKBACK_ROWS),
        run.request_rows(org, [namespace], 0, codes.REQUEST_LOOKBACK_ROWS),
    )
    # Each statement answers newest first: one merge of the two, no sort.
    rows = heapq.merge(requests, passes, key=_written_s, reverse=True)
    cut = [
        _written_s(read[-1])[0]
        for read, bound in (
            (passes, codes.OPINION_LOOKBACK_ROWS),
            (requests, codes.REQUEST_LOOKBACK_ROWS),
        )
        if len(read) >= bound
    ]
    oldest = [_written_s(read[-1])[0] for read in (passes, requests) if read]
    return Lookback(
        rows=tuple((_written_s(row)[0], run.pass_metadata(row)) for row in rows),
        whole_from_s=max(cut) if cut else min(oldest, default=None),
    )


async def _lookback(org: str, namespace: str) -> list[dict[str, Any]]:
    """The metadata of the rows `read_lookback` reads, the newest row first."""
    return [metadata for _, metadata in (await read_lookback(org, namespace)).rows]


async def _landed_lookback(org: str, namespace: str) -> list[dict[str, Any]]:
    """`_lookback` as of every write that landed, for the worker's step. A tick closes
    a request a moment before the namespace's pass reads what was asked: read from a
    replica that has not caught up, the pass would ask about each proposal again."""
    with own_write_reads():
        return await _lookback(org, namespace)


def _opinion_keys(lookback: Sequence[Mapping[str, Any]]) -> set[tuple[str, str, int]]:
    """What the rows of `lookback` hold an opinion on: each as the proposal's id, the
    hash prefix of its content and the guide's revision."""
    return {
        (o.memory_id, o.hash_prefix, o.guide_revision) for m in lookback for o in _opinions_of(m)
    }


async def opinion_keys(org: str, namespace: str) -> set[tuple[str, str, int]]:
    """What the namespace's lookback holds an opinion on, as of every write that
    landed: a proposal whose id, hash prefix and guide revision are in it is not asked
    about again. The step's selection and the plan of `curator.opinions_request` both
    read it here, so a request names no proposal the worker would pass over."""
    return _opinion_keys(await _landed_lookback(org, namespace))


async def _under_cap(org: str, namespace: str) -> bool:
    """Whether the step may spend more in the namespace (`gates.under_cap`). The calls
    finished so far are flushed first, so the read sees them."""
    await get_emitter().flush_now()
    return await gates.under_cap(org, namespace)


async def _eligible(org: str, namespace: str, guide_revision: int) -> list[dict[str, Any]]:
    """The proposals to take up, at most `OPINIONS_A_PASS`: the pending ones a model may
    be sent that have no stored opinion on their content at this revision of the guide.
    The newest first, and those an earlier pass took up without an opinion after the
    others, so a proposal that never gets one keeps no other from its turn. Each with
    its `hash_prefix`; no value is read."""
    rows = await store.opinion_rows(org, namespace, limit=int(settings.memory_proposals_scan_cap))
    if not rows:
        return []
    passes = await _landed_lookback(org, namespace)
    asked = _opinion_keys(passes)
    unanswered = {key for m in passes for key in _unanswered_of(m)}
    todo = [
        {**r, "hash_prefix": hash_prefix(r["content_sha256"])} for r in rows if r["content_sha256"]
    ]
    todo = [r for r in todo if (r["id"], r["hash_prefix"], guide_revision) not in asked]
    # A stable sort: each of the two groups stays newest first.
    todo.sort(key=lambda r: (r["id"], r["hash_prefix"], guide_revision) in unanswered)
    return todo[: codes.OPINIONS_A_PASS]


async def _chosen(
    org: str, namespace: str, guide_revision: int, chosen: Sequence[tuple[str, str]]
) -> list[dict[str, Any]]:
    """The proposals a request names that are still to ask about, in the request's
    order: each `(id, hash prefix)` of `chosen` whose row is a pending proposal a model
    may be sent, holds the content the prefix was taken of, and has no stored opinion
    on it at this revision of the guide. The rows are read by id in the namespace, so
    an id of another namespace or of a row no model may be sent names nothing. The
    bound is the step's own, whatever the row names: the first `OPINIONS_A_PASS`
    distinct ids, as many as a pass takes up, each with the prefix it is first named
    with."""
    first: dict[str, str] = {}
    for memory_id, prefix in chosen:
        first.setdefault(memory_id, prefix)
    chosen = list(first.items())[: codes.OPINIONS_A_PASS]
    ids = [memory_id for memory_id, _ in chosen]
    if not ids:
        return []
    rows = {
        r["id"]: {**r, "hash_prefix": hash_prefix(r["content_sha256"])}
        for r in await store.opinion_rows(org, namespace, limit=len(ids), ids=ids)
        if r["content_sha256"]
    }
    asked = await opinion_keys(org, namespace)
    return [
        rows[memory_id]
        for memory_id, prefix in chosen
        if memory_id in rows
        and rows[memory_id]["hash_prefix"] == prefix
        and (memory_id, prefix, guide_revision) not in asked
    ]


async def _ask(
    org: str, namespace: str, guide: str, text: str, capture: str, work: ModelWork
) -> tuple[str, str] | None:
    """One call: the verdict and the reason for the proposal `text`, or None for an
    answer outside the closed sets. The call is the namespace's: made for
    `(org, namespace, loom-curator, -, -)` and recorded under `OPERATION`, whether it
    answers or fails."""
    genai.set_identity(
        org=org,
        namespace=namespace,
        agent=PASS_AGENT,
        user_id="-",
        session_id="-",
        operation=OPERATION,
        capture_level=capture,
    )
    started = time.monotonic()
    spend = cost_accumulator.begin_op()
    work.llm_calls += 1
    try:
        with genai.llm_stage("curator_advice"), customer.for_org(org, namespace=namespace):
            out = await asyncio.wait_for(
                llm_client.get_llm_client().complete(
                    OPINION_SYSTEM,
                    opinion_user(guide, text, new_nonce(guide, text)),
                    max_tokens=llm_max_tokens("curator_advice"),
                    response_format={"type": "json_object"},
                ),
                timeout=codes.OPINION_CALL_SECONDS,
            )
    finally:
        work.spend_usd += spend.cost_usd
        work.unpriced |= not all(cost_accumulator.is_priced(model) for model in spend.by_model)
        emit_worker_cost_event_for(
            org=org, namespace=namespace, operation=OPERATION, started=started, agent=PASS_AGENT
        )
    return parse_opinion(strip_code_fence(getattr(out, "text", "") or ""))


async def _gate(org: str, namespace: str, began: float, work: ModelWork) -> bool:
    """Whether the next call may start, read before every call: the step still has
    time and `gate` lets a call out."""
    pass_context.check_stop()
    if time.monotonic() - began >= codes.OPINION_START_SECONDS:
        return False
    return await gate(org, namespace, work)


async def gate(org: str, namespace: str, work: ModelWork) -> bool:
    """Whether a call may be made for the namespace, read before every call of a pass:
    its mode is still `assist`, the org's model calls are on and the curator's share of
    the cap is unspent. What stops the model work is left on `work`."""
    if await store.pass_mode(org, namespace) != codes.MODE_ASSIST:
        work.mode_changed = True
    elif not await gates.model_on(org, namespace):
        work.code = codes.MODEL_OFF
    elif not await _under_cap(org, namespace):
        work.code = codes.MODEL_OVER_CAP
    else:
        return True
    return False


async def run_step(
    org: str, namespace: str, began: float, *, chosen: Sequence[tuple[str, str]] | None = None
) -> ModelWork:
    """The model step of the pass that began at `began` (monotonic): ask about the
    eligible proposals one at a time, and answer what the pass row stores of it. A gate
    that stops the step, a failed call and an answer outside the closed sets leave the
    pass as it is: the proposals not reached wait for the next pass. A proposal whose
    text reads as `high` is passed over, so nothing of it is sent.

    With `chosen`, the step of a request for opinions taken at `began`: it asks about
    the proposals the request names, each by its id and the hash prefix of the content
    the request was filed on, and about no other. Every gate and bound is the pass's."""
    work = ModelWork()
    if not await gates.provider():
        work.code = codes.MODEL_NO_PROVIDER
        return work
    if not await gates.model_on(org, namespace):
        work.code = codes.MODEL_OFF
        return work
    guide = await gates.guide(org, namespace)
    # Nothing of a namespace that mirrors a source or holds a code store is sent to a
    # model.
    if guide is None or is_reserved_name(namespace):
        return work
    todo = await (
        _eligible(org, namespace, guide.revision)
        if chosen is None
        else _chosen(org, namespace, guide.revision, chosen)
    )
    texts = await store.opinion_texts(org, namespace, todo, chars=codes.OPINION_TEXT_MAX)
    capture = await capture_consent.resolve_or_off(org, namespace) if texts else "off"
    # Calls in a row that raised or ran out of time.
    failures = 0
    for row in todo:
        text = texts.get(row["id"])
        if not text:
            continue  # empty, or rewritten, decided or marked high since it was listed
        taken = {"memory_id": row["id"], "hash_prefix": row["hash_prefix"]}
        # The mark is its writer's word, and a deployment can leave every row unmarked:
        # the text is read here, whatever the row says.
        if reads_high(text):
            work.unanswered.append({**taken, "guide_revision": guide.revision})
            continue
        if not await _gate(org, namespace, began, work):
            break
        parsed = None
        try:
            parsed = await _ask(org, namespace, guide.content, text, capture, work)
        except (customer.ModelCallsDisabled, customer.SwitchUnread):
            # Switched off, or no longer read, since the gate read the switch.
            work.code = codes.MODEL_OFF
            break
        except TimeoutError as e:
            failures += 1
            pass_context.note_failure(e, "timeout")
        except Exception as e:  # noqa: BLE001 — one proposal's failed call must not fail the pass
            failures += 1
            pass_context.note_failure(e, "model_error")
        else:
            # The provider answered, inside the sets or not: it is not down.
            failures = 0
            if parsed is None:
                wrong = ValueError("an answer outside the closed sets")
                pass_context.note_failure(wrong, "invalid_output")
        if parsed is None:
            work.unanswered.append({**taken, "guide_revision": guide.revision})
        else:
            verdict, reason = parsed
            work.opinions.append(
                {**taken, "verdict": verdict, "reason": reason, "guide_revision": guide.revision}
            )
        if failures >= codes.OPINION_FAILURES_STOP:
            work.code = codes.MODEL_UNAVAILABLE
            break
    if work.code == codes.MODEL_NOT_CALLED and work.llm_calls:
        work.code = codes.MODEL_OK
    return work


async def current_opinions(
    org: str, namespace: str, lookback: Lookback | None = None
) -> CuratorOpinions:
    """The stored opinions of the pending proposals a model may be sent, the newest
    proposal first. A verdict is served only for a proposal's content now at the
    guide's revision now: the newest opinion whose hash prefix and guide revision are
    both the current ones. A proposal with stored opinions and none of that kind is
    listed as withheld, with `evidence_changed` when one of them is on its content now
    and `proposal_changed` otherwise. Nothing outside `assist` mode, without a guide or
    with no such proposal. With more such proposals than one listing reads the section
    answers `too_large`: a cut list would read as complete. The stored opinions come
    from `lookback`, the call's one read of them, when the caller shares it.

    The guide is read last and sequentially: a revision saved while the opinions were
    read, or a moment ago on another replica, is the one the comparison uses."""
    if await store.pass_mode(org, namespace) != codes.MODE_ASSIST:
        return CuratorOpinions()
    cap = int(settings.memory_proposals_scan_cap)
    rows = await store.opinion_rows(org, namespace, limit=cap + 1)
    if len(rows) > cap:
        return CuratorOpinions(unavailable=codes.TOO_LARGE)
    if not rows:
        return CuratorOpinions()
    read = lookback if lookback is not None else await read_lookback(org, namespace)
    stored = [o for _, metadata in read.rows for o in _opinions_of(metadata)]
    with own_write_reads():
        guide = await gates.guide(org, namespace)
    if guide is None:
        return CuratorOpinions()
    # The keyed prefix cannot be computed in a statement: the key never leaves the
    # process.
    current = {r["id"]: hash_prefix(r["content_sha256"]) for r in rows}
    served: dict[str, _Stored] = {}
    # Proposals with a stored opinion on other text or another revision, each with
    # whether one of those opinions is on its content now.
    unserved: dict[str, bool] = {}
    for o in stored:
        prefix = current.get(o.memory_id)
        if prefix is None:
            continue
        same_text = o.hash_prefix == prefix
        if same_text and o.guide_revision == guide.revision:
            served.setdefault(o.memory_id, o)
        else:
            unserved[o.memory_id] = unserved.get(o.memory_id, False) or same_text
    out = CuratorOpinions()
    for r in rows:
        said = served.get(r["id"])
        if said is not None:
            out.items.append(
                CuratorOpinion(
                    memory_id=said.memory_id,
                    memory_key=r["memory_key"],
                    verdict=CuratorCode(code=said.verdict, title=VERDICT_TITLES[said.verdict]),
                    reason=CuratorCode(code=said.reason, title=REASON_TITLES[said.reason]),
                    guide_revision=said.guide_revision,
                    prompt_version=said.prompt_version,
                )
            )
        elif r["id"] in unserved:
            reason = EVIDENCE_CHANGED if unserved[r["id"]] else PROPOSAL_CHANGED
            out.withheld.append(
                CuratorWithheldOpinion(
                    memory_id=r["id"],
                    memory_key=r["memory_key"],
                    reason=reason,
                    title=WITHHELD_TITLES[reason],
                )
            )
    return out


@dataclass(frozen=True, slots=True)
class Overridden:
    """The decisions people made against the model's stored opinion."""

    count: int = 0
    # The second the stored opinions behind `count` reach back to; None when no row
    # read holds an opinion.
    since_s: int | None = None
    # `too_large` when the count was not computed.
    unavailable: str = ""


async def overridden(org: str, namespace: str, read: Lookback) -> Overridden:
    """How many decisions of the last 30 days a person made against the model's stored
    opinion, in every curator mode. A decision counts when the newest opinion stored
    on the decided content, in a pass row or a request row that started before the
    decision, says the opposite: an acceptance of `does_not_fit`, a rejection of
    `fits`. An `unclear` verdict, an opinion on other content, one stored after the
    decision and a decision by anything that is not a person count as none; the
    guide's revision is not compared, and a rejection a later reopen undid counts as
    none.

    The rows read are whole from `since_s` (`Lookback.whole_from_s`): an earlier
    decision is not counted, and neither is a later one whose opinion is in a row that
    was not read. With no `fits` or `does_not_fit` opinion in the rows no decision is
    read. With more decisions than `OVERRIDE_DECISION_ROWS` the count is withheld: a
    cut count would read as whole."""
    # Each proposal's judged content, by id and hash prefix: the start and the verdict
    # of every row that holds an opinion on it, the newest row first. `unclear` is
    # kept: the newest opinion before a decision is the one compared, so an `unclear`
    # one hides an older verdict.
    judged: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for started_s, metadata in read.rows:
        for o in _opinions_of(metadata):
            judged.setdefault((o.memory_id, o.hash_prefix), []).append((started_s, o.verdict))
    if not judged or read.whole_from_s is None:
        return Overridden()
    # A proposal whose opinions are all `unclear` has no decision that could count.
    ids = {
        memory_id
        for (memory_id, _), stored in judged.items()
        if any(verdict in codes.OVERRIDDEN_BY.values() for _, verdict in stored)
    }
    if not ids:
        return Overridden(since_s=read.whole_from_s)
    decisions = await store.decisions_by_people(
        org,
        namespace,
        sorted(ids),
        since_s=read.whole_from_s,
        limit=codes.OVERRIDE_DECISION_ROWS,
    )
    if len(decisions) > codes.OVERRIDE_DECISION_ROWS:
        return Overridden(unavailable=codes.TOO_LARGE)
    # A rejection a reopen undid is no decision, as in the counts beside this one.
    standing = codes.standing_decisions(decisions)
    # The keyed prefix cannot be computed in a statement: the key never leaves the
    # process. One hash a distinct content, whatever the number of decisions on it.
    prefixes = {sha: hash_prefix(sha) for sha in {d["content_sha256"] for d in standing}}
    count = 0
    for decision in standing:
        stored = judged.get((decision["id"], prefixes[decision["content_sha256"]]), ())
        said = next((v for started_s, v in stored if started_s * 1000 < decision["decided_ms"]), "")
        count += said == codes.OVERRIDDEN_BY[decision["event_type"]]
    return Overridden(count=count, since_s=read.whole_from_s)
