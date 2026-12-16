"""`curator.opinions_request`: a namespace admin asks for a model's opinion on chosen
pending proposals.

The operation calls no model. It answers the plan: the proposals a request would ask
about, the ids it would pass over with why, and what the calls are estimated to cost.
With `dry_run` false it files the request, a row of the run ledger the curator's worker
serves at its next tick under the gates and the cost cap of a pass
(`server/memory/workers/curator.py`). A namespace holds one open request at a time: the
row is written under the namespace's curator lease, after the newest request and the
mode were read again.

A request needs what a pass and its opinions need (`curator_gates.first_unmet`), and one
that is unmet or cannot be read refuses. Only a pending proposal of the namespace's
shared scope that is not marked `high`, whose text is not empty and does not read as
sensitive, and that has no stored opinion on its content at the guide's revision is
asked about. An id of another namespace, a missing one and a malformed one read the
same, with no key. Under the Postgres memory authority the reads start once ClickHouse
holds every revision the namespace committed (`pg_validation.published_reads`); past
that wait, or with Postgres down, the call answers that 503.

The request row holds ids, keyed hash prefixes and counts. The requester is named in
the audit row alone, which holds counts and the request's id (docs/architecture/curator.md).
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.core.ch import sequential_reads
from server.core.errors import OverloadedError, PreconditionFailedError
from server.core.leases import LeaseBusy, cluster_lease
from server.identity.api.models_namespace_guide import NamespaceGuideGetOutput
from server.memory.api.models_curator import (
    CuratorAsked,
    CuratorEstimate,
    CuratorOpinionsRequestInput,
    CuratorOpinionsRequestOutput,
    CuratorPassedOver,
)
from server.memory.app import curator_gates as gates
from server.memory.app import curator_opinions, curator_status
from server.memory.app.provenance import writer_actor
from server.memory.app.search import pg_validation
from server.memory.domain import curator as codes
from server.memory.domain.curator_prompts import OPINION_SYSTEM, opinion_user
from server.memory.domain.prompt_fence import new_nonce
from server.memory.domain.sensitivity import reads_high
from server.memory.store import curator as store
from server.observability import audit, cost_accumulator
from server.settings import settings
from server.settings.budgets import llm_max_tokens
from server.tasks.app import run
from server.tasks.domain.session_runs import request_filed_s

# What the audit row of a filed request is written under.
AUDIT_EVENT = "curator.opinions_request"

# How long the filing holds the namespace's curator lease at the most, and the wait a
# caller is told when a pass or the worker holds it.
LEASE_SECONDS = 30  # not a setting: two reads and one insert; a pass's own bound is 120
BUSY_RETRY_SECONDS = 5  # not a setting: the hint of the 503, shorter than a pass

# The role that can change a prerequisite, in words.
_WHO = {
    codes.BY_OPERATOR: "an operator",
    codes.BY_ORG_ADMIN: "an org admin",
    codes.BY_NAMESPACE_ADMIN: "a namespace admin",
}
# The estimate's characters a token: fewer than most text has, so it leans high.
_CHARS_A_TOKEN = 4  # not a setting: the estimate's rule, which the op's reference states


@dataclass(slots=True)
class _Plan:
    """What a request for the ids sent would do."""

    asked: list[CuratorAsked] = field(default_factory=list)
    passed_over: list[CuratorPassedOver] = field(default_factory=list)
    # Each proposal asked about as the request row names it: its id and the keyed
    # prefix of its content hash.
    chosen: list[tuple[str, str]] = field(default_factory=list)
    # The cut text of each proposal asked about, in the order of `asked`.
    texts: list[str] = field(default_factory=list)


async def handle_curator_opinions_request(
    input: CuratorOpinionsRequestInput,
) -> CuratorOpinionsRequestOutput:
    # As `curator.status`: under the Postgres memory authority the reads start once
    # ClickHouse holds every revision the namespace committed, or the call answers 503.
    async with pg_validation.published_reads(input.org, [input.namespace]):
        return await _request(input)


async def _request(input: CuratorOpinionsRequestInput) -> CuratorOpinionsRequestOutput:
    org, namespace = input.org, input.namespace
    unmet = await gates.first_unmet(org, namespace)
    if unmet is not None:
        raise await _unmet(org, namespace, unmet)
    await _newest_filed_s(org, namespace)
    guide = await gates.guide(org, namespace)
    if guide is None:  # deleted since the gates were read
        raise await _unmet(org, namespace, _prerequisite("guide"))
    plan = await _plan(org, namespace, input.memory_ids, guide)
    estimate = _estimate(guide.content, plan.texts)
    out = CuratorOpinionsRequestOutput(
        dry_run=input.dry_run,
        asked=plan.asked,
        passed_over=plan.passed_over,
        estimate=estimate,
        starts_within_s=codes.REQUEST_STARTS_WITHIN_SECONDS,
    )
    if input.dry_run:
        return out
    if not plan.chosen:
        return out.model_copy(update={"state": codes.REQUEST_NOTHING_TO_ASK})
    request_id = await _file(org, namespace, plan.chosen)
    await audit.emit(
        AUDIT_EVENT,
        org=org,
        namespace=namespace,
        actor=writer_actor(),
        subject={
            "request_id": request_id,
            "asked": len(plan.asked),
            "passed_over": len(plan.passed_over),
            "estimate_calls": estimate.calls,
            "estimate_usd": estimate.usd,
            "priced": estimate.priced,
        },
    )
    return out.model_copy(update={"request_id": request_id, "state": codes.REQUEST_QUEUED})


def _prerequisite(code: str) -> codes.Prerequisite:
    return next(p for p in codes.SETUP if p.code == code)


async def _unmet(org: str, namespace: str, unmet: codes.Prerequisite) -> PreconditionFailedError:
    """The refusal for a prerequisite that does not hold: its code, title and who can
    change it, as `curator.status` lists it under `setup`. An unmet mode that reads as
    another than `assist` is named in the message."""
    if unmet.code == "mode":
        try:
            mode = await store.pass_mode(org, namespace)
        except Exception:  # noqa: BLE001 — a mode that cannot be read refuses as any unread prerequisite
            mode = ""
        if mode and mode != codes.MODE_ASSIST:
            return _not_assist(mode)
    return PreconditionFailedError(
        f"`{unmet.title}` does not hold; {_WHO[unmet.changed_by]} can change it",
        gate=unmet.code,
        title=unmet.title,
        changed_by=unmet.changed_by,
    )


def _not_assist(mode: str) -> PreconditionFailedError:
    """The refusal for a namespace whose stored mode is `mode`, not `assist`."""
    gate = _prerequisite("mode")
    return PreconditionFailedError(
        f"the namespace's curator mode is `{mode}`; opinions are asked for in "
        f"`{codes.MODE_ASSIST}` mode, which a namespace admin sets",
        gate=gate.code,
        title=gate.title,
        changed_by=gate.changed_by,
    )


async def _newest_filed_s(org: str, namespace: str) -> int:
    """The epoch second the namespace's newest request was filed in, 0 for a namespace
    with none. Refuses while that request is `queued` or `running`: a namespace holds
    one open request. A closed, expired or abandoned one blocks nothing, and only the
    worker closes a row."""
    newest = await curator_status.newest_request(org, namespace)
    if newest is None:
        return 0
    if newest.state in (codes.REQUEST_QUEUED, codes.REQUEST_RUNNING):
        raise PreconditionFailedError(
            f"a request for opinions is {newest.state} in the namespace: {newest.request_id}",
            request_id=newest.request_id,
            state=newest.state,
        )
    return request_filed_s(newest.request_id)


def _passed(memory_id: str, code: str, memory_key: str = "") -> CuratorPassedOver:
    return CuratorPassedOver(
        memory_id=memory_id,
        memory_key=memory_key,
        code=code,
        title=codes.PASSED_OVER_TITLES[code],
    )


def _why_passed(row: Mapping[str, Any], text: str | None, has_opinion: bool) -> str:
    """Why the pending proposal `row` is not asked about, '' when it is: the first that
    holds. `text` is its cut text, None for a row no model may be sent or one rewritten
    or decided since it was read."""
    if row["high"]:
        return codes.PASSED_SENSITIVE
    if row["scoped"]:
        return codes.PASSED_SCOPED
    if text is None:
        return codes.PASSED_NOT_PENDING
    if not text:
        return codes.PASSED_NO_TEXT
    if reads_high(text):
        return codes.PASSED_SENSITIVE
    return codes.PASSED_HAS_OPINION if has_opinion else ""


async def _plan(
    org: str, namespace: str, memory_ids: Sequence[str], guide: NamespaceGuideGetOutput
) -> _Plan:
    """What a request for `memory_ids` would ask about and pass over, each id once in
    the order sent. The rows are read by id inside the namespace, so an id of another
    namespace reads as a missing one. An id that is no UUID is not bound."""
    sent = list(dict.fromkeys(memory_ids))
    found = await store.chosen_rows(org, namespace, [i for i in sent if codes.is_memory_id(i)])
    # A row without a content hash names no content an opinion could be stored on.
    rows = {r["id"]: r for r in found if r["content_sha256"]}
    sendable = [r for r in rows.values() if not r["high"] and not r["scoped"]]
    stored: set[tuple[str, str, int]] = set()
    texts: dict[str, str] = {}
    if sendable:
        stored, texts = await asyncio.gather(
            curator_opinions.opinion_keys(org, namespace),
            store.opinion_texts(org, namespace, sendable, chars=codes.OPINION_TEXT_MAX),
        )
    plan = _Plan()
    for memory_id in sent:
        row = rows.get(memory_id)
        if row is None:
            plan.passed_over.append(_passed(memory_id, codes.PASSED_NOT_PENDING))
            continue
        prefix = curator_opinions.hash_prefix(row["content_sha256"])
        text = texts.get(memory_id)
        why = _why_passed(row, text, (memory_id, prefix, guide.revision) in stored)
        if why:
            # A row that reads as not pending answers no key, as a missing one.
            key = "" if why == codes.PASSED_NOT_PENDING else row["memory_key"]
            plan.passed_over.append(_passed(memory_id, why, key))
            continue
        plan.asked.append(CuratorAsked(memory_id=memory_id, memory_key=row["memory_key"]))
        plan.chosen.append((memory_id, prefix))
        plan.texts.append(text or "")
    return plan


def _estimate(guide: str, texts: Sequence[str]) -> CuratorEstimate:
    """What the calls for `texts` are estimated to cost on the deployment's model: for
    each, the characters of the system text and of the prompt the worker would send at
    four a token, and the step's whole output limit. A model the price table does not
    hold has no figure: unknown, never zero. The estimate is not compared with what is
    left of the curator's share of the cap, which the worker reads before each call."""
    model = str(settings.llm_model)
    priced = cost_accumulator.is_priced(model)
    if not texts:
        return CuratorEstimate(calls=0, usd=0.0, priced=priced)
    if not priced:
        return CuratorEstimate(calls=len(texts), usd=None, priced=False)
    output_tokens = llm_max_tokens("curator_advice")
    usd = sum(
        cost_accumulator.llm_cost_usd(
            model,
            math.ceil(
                (len(OPINION_SYSTEM) + len(opinion_user(guide, text, new_nonce(guide, text))))
                / _CHARS_A_TOKEN
            ),
            output_tokens,
        )
        for text in texts
    )
    return CuratorEstimate(calls=len(texts), usd=round(usd, 6), priced=True)


async def _file(org: str, namespace: str, chosen: Sequence[tuple[str, str]]) -> str:
    """Write the request row for `chosen` under the namespace's curator lease, the one
    a pass and the worker's take of a request hold, and return its id. The newest
    request and the mode are read again under the lease, as of every write that landed,
    so two filings at once leave one row. The id names a second later than the newest
    request's, so no request writes onto another's row. A lease another holder keeps is
    a 503 to retry: the filing never waits for a pass to end."""
    try:
        async with cluster_lease(f"curator:{org}:{namespace}", ttl_s=LEASE_SECONDS):
            with sequential_reads():
                mode = await store.pass_mode(org, namespace)
                newest_s = await _newest_filed_s(org, namespace)
            if mode != codes.MODE_ASSIST:
                raise _not_assist(mode)
            filed_s = max(int(time.time()), newest_s + 1)
            row = await run.open_request(
                org, namespace, filed_s, codes.request_open_metadata(list(chosen))
            )
    except LeaseBusy:
        raise OverloadedError(
            "the curator is busy in the namespace; retry", retry_after_s=BUSY_RETRY_SECONDS
        ) from None
    return str(row["run_id"])
