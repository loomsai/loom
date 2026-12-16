"""namespace.tune_apply — applies the guide and category drafts of `namespace.tune` that
a person reviewed, and answers what happened to each.

A proposal names a draft by its target, its id and the revision it was read at, never by
a value: the server computes the drafts again, once per call and before the first write,
and applies only a draft it would still propose, with the arguments it computed and the
guard the draft's own op has. A draft that moved since it was read is refused, one that
is no longer proposed is not applied, and one proposal's outcome never stops the next.
The other targets (extraction instructions, deployment settings, ontology drafts) keep
their own route and are answered `not_applicable` without a read.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from fastapi import HTTPException

from server.core.errors import LoomServerError, PreconditionFailedError, caller_text
from server.core.logging_config import request_id_var
from server.identity.api.models_namespace_catalog import NamespaceRegisterCategoryInput
from server.identity.api.models_namespace_guide import NamespaceGuideSetInput
from server.identity.api.models_namespace_tune import (
    NamespaceTuneApplyInput,
    NamespaceTuneApplyOutput,
    NamespaceTuneInput,
    TuneApplyProposal,
    TuneApplyResult,
    TuneProposal,
    TuneUndo,
)
from server.identity.app.namespace_catalog import handle_namespace_register_category
from server.identity.app.namespace_guide import handle_namespace_guide_set
from server.identity.app.namespace_tune import (
    GuideAndCategoryDrafts,
    TuneRun,
    guide_and_category_drafts,
)
from server.memory.app.search import pg_validation

log = logging.getLogger(__name__)

# The targets this op applies, each with the op whose handler writes it.
INNER_OPS: dict[str, str] = {
    "namespace.guide": "namespace.guide_set",
    "namespace.category": "namespace.register_category",
}
# Where each other target is applied.
_NOT_APPLIED_HERE: dict[str, str] = {
    "extraction_instructions.request": (
        "Not applied here: each writer sends these instructions with its own extraction requests."
    ),
    "namespace.ontology": (
        "Not applied here: an admin of the namespace accepts or rejects it with "
        "namespace.register_ontology, the draft's own write."
    ),
    "settings.knowledge_chunking": (
        "Not applied here: a platform admin changes this deployment setting on the settings route."
    ),
    "settings.document_extractors_json": (
        "Not applied here: this deployment setting is read at startup and is changed in the "
        "deployment's environment."
    ),
}
_NOT_PROPOSED = "No draft of this target has this id now; read the drafts again."
_GUIDE_MOVED = "The guide is at another revision than the draft was read at; read the drafts again."
_CATEGORY_REVISION = "A category draft has no revision; send its current_revision as null."
_GUIDE_HELD = "The guide already holds this text."
_CATEGORY_MOVED = (
    "A category of this name was registered after the drafts were read; read the drafts again."
)
_CATEGORY_HELD = "The category is already registered with this description."
_CATEGORY_APPLIED = "Corrected by registering the category again; it is not removed."
_CATEGORY_UNEMBEDDED = " Category search finds it once it is embedded."
_REFUSED = "PRECONDITION_FAILED"


async def handle_namespace_tune_apply(input: NamespaceTuneApplyInput) -> NamespaceTuneApplyOutput:
    drafts: GuideAndCategoryDrafts | None = None
    if any(p.target in INNER_OPS for p in input.proposals):
        # The values the drafts were read with, and tune's defaults for the rest.
        run = TuneRun(
            NamespaceTuneInput(
                org=input.org,
                namespace=input.namespace,
                min_rows=input.min_rows,
                max_category_proposals=input.max_category_proposals,
            )
        )
        # No `skip`: under the Postgres memory authority a projection that is behind, or
        # Postgres down, fails the call here, before any write.
        async with pg_validation.published_reads(input.org, [input.namespace]):
            drafts = await guide_and_category_drafts(
                run, evidence=False, agents=[], agents_total=None
            )
    results = [await _apply(p, drafts) for p in input.proposals]
    counts = Counter[str](r.status for r in results)
    return NamespaceTuneApplyOutput(results=results, **counts)


async def _apply(p: TuneApplyProposal, drafts: GuideAndCategoryDrafts | None) -> TuneApplyResult:
    """One proposal's result: the draft it names is written only when the drafts
    computed for this call hold it at the revision sent."""
    base: dict[str, Any] = {"id": p.id, "target": p.target}
    if drafts is None or p.target not in INNER_OPS:
        return TuneApplyResult(
            **base, status="not_applicable", detail=_NOT_APPLIED_HERE.get(p.target, "")
        )
    if p.target in drafts.unread:
        return TuneApplyResult(**base, status="failed", detail=drafts.unread[p.target])
    of_target = [drafts.guide] if p.target == "namespace.guide" else drafts.categories
    draft = next((d for d in of_target if d is not None and d.id == p.id), None)
    if draft is None:
        return TuneApplyResult(**base, status="not_proposed", detail=_NOT_PROPOSED)
    if draft.current_revision != p.current_revision:
        moved = _GUIDE_MOVED if p.target == "namespace.guide" else _CATEGORY_REVISION
        return TuneApplyResult(**base, status="refused", code=_REFUSED, detail=moved)
    try:
        if p.target == "namespace.guide":
            return await _apply_guide(draft, base)
        return await _apply_category(draft, base)
    except HTTPException as e:
        # A `{code, message}` detail is written for the caller; any other is not shown.
        told: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
        code, message = str(told.get("code", e.status_code)), told.get("message")
        detail = f"{code}: {message}"[:300] if message else code
        return TuneApplyResult(**base, status="failed", code=code, detail=detail)
    except LoomServerError as e:  # a typed error's message is written for the caller
        log.warning("namespace.tune_apply: %s failed for %s: %s", p.target, p.id, e)
        return TuneApplyResult(**base, status="failed", code=e.code, detail=caller_text(e)[:300])
    except Exception as e:  # one proposal's failure must not stop the next
        log.exception("namespace.tune_apply: %s failed for %s", p.target, p.id)
        # The exception's text can carry a statement or stored text: the caller gets its
        # kind and the request id, the server log the rest.
        rid = request_id_var.get() or "-"
        return TuneApplyResult(
            **base,
            status="failed",
            detail=f"{type(e).__name__}: see the server log, request_id={rid}",
        )


async def _apply_guide(draft: TuneProposal, base: dict[str, Any]) -> TuneApplyResult:
    """The guide draft through `namespace.guide_set`, held to the revision it was drafted at."""
    out = await handle_namespace_guide_set(NamespaceGuideSetInput(**draft.apply.args))
    if out.written:
        undo = TuneUndo(
            op=INNER_OPS["namespace.guide"],
            restore_revision=int(draft.current_revision or 0),
            expected_revision=out.revision,
        )
        return TuneApplyResult(**base, status="applied", revision=out.revision, undo=undo)
    if out.conflict:
        return TuneApplyResult(
            **base, status="refused", code=_REFUSED, detail=_GUIDE_MOVED, revision=out.revision
        )
    return TuneApplyResult(**base, status="noop", detail=_GUIDE_HELD, revision=out.revision)


async def _apply_category(draft: TuneProposal, base: dict[str, Any]) -> TuneApplyResult:
    """The category draft through `namespace.register_category`, whose arguments refuse a
    name registered since the draft."""
    try:
        out = await handle_namespace_register_category(
            NamespaceRegisterCategoryInput(**draft.apply.args)
        )
    except PreconditionFailedError:
        # The guard's message names the category, which the answer leaves out.
        return TuneApplyResult(**base, status="refused", code=_REFUSED, detail=_CATEGORY_MOVED)
    if not out.written:
        return TuneApplyResult(**base, status="noop", detail=_CATEGORY_HELD)
    detail = _CATEGORY_APPLIED + ("" if out.embedded else _CATEGORY_UNEMBEDDED)
    return TuneApplyResult(**base, status="applied", detail=detail)


def audit_subject(input: NamespaceTuneApplyInput, response: dict[str, Any]) -> dict[str, Any]:
    """What a call's audit row records: the values the drafts were computed with and,
    per proposal, which draft it named and what happened to it. Never a text."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "min_rows": input.min_rows,
        "max_category_proposals": input.max_category_proposals,
        "proposals": [
            {k: r[k] for k in ("target", "id", "status", "revision")} for r in response["results"]
        ],
    }
