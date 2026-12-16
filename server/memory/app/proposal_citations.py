"""A proposal's citations: checked when it is written, counted again for each reader.

`memory.set(proposed=true, citations=[...])` checks each quote under the writer's token
and keeps, on the proposal's row, a reference to each cited document revision
(`server.knowledge.domain.citation_pointer`): the grade `cited` and no quoted text.
`memory.proposals` and an acceptance through `memory.proposal_decide` check the stored
tokens again under the caller's token and answer the counts (`checked`). A count is
advice for the reviewer: it changes no advice, order or decision, and a check that
cannot run is reported as such, never as a count.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from server.core.errors import ValidationError
from server.knowledge.app import citations
from server.knowledge.domain import citation_pointer
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_proposals import ProposalCitationCheck
from server.memory.domain.grounding import CITED
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

log = logging.getLogger(__name__)

# The shape of a `memory.proposals` page that checked citations
# (`OP_SHAPE_BUDGETS_P99_MS`).
CITATIONS_SHAPE = "citations"

_OVER_BUDGET = ProposalCitationCheck(checked=False, reason="over_budget")
_UNAVAILABLE = ProposalCitationCheck(checked=False, reason="unavailable")


async def attach(input: MemorySetInput) -> None:
    """Check the citations of the write `input` under the writer's token and set the
    grade and the references its row stores. A refusal stores nothing.

    A write in the namespace-wide scope cites only the namespace's own shared
    documents: every reader of the namespace reads the row, so its references name
    nothing another namespace or one user holds. A cited address with no document is
    not refused: it is counted as missed."""
    if not input.proposed:
        raise ValidationError(
            "`citations` go with a proposal; send `proposed: true`",
            reason="citations_need_proposed",
        )
    citation_pointer.refuse_oversized(c.ref.key for c in input.citations)
    if input.user_id == "-" and input.session_id == "-":
        await _refuse_unshared(input)
    references = await citations.cite(input.org, input.namespace, input.citations)
    input._evidence = citation_pointer.wrap(references)
    input._grounding = CITED


async def _refuse_unshared(input: MemorySetInput) -> None:
    """Refuse a citation of another namespace's document, or of one user's."""
    n = await citations.first_unshared(input.org, input.namespace, input.citations)
    if n is not None:
        raise ValidationError(
            f"citations[{n}]: a proposal for the whole namespace cites only the "
            "namespace's own shared documents",
            reason="citation_not_shared",
            index=n,
        )


async def checked(
    org: str,
    namespace: str,
    cited: Sequence[Sequence[Mapping[str, Any]] | None],
    *,
    op: str,
    shape: str = "",
) -> list[ProposalCitationCheck | None]:
    """The citation check of each row, in order, from one quote check under the
    caller's token. `cited` holds each row's references; a row with none answers None.
    A row whose references were not read (None) answers `unavailable`, never as a row
    that cites nothing, and the rows so answered record the degradation
    `citations_unread` for `op`.

    One check takes `citation_pointer.MAX_TOKENS` tokens: rows are taken in order
    while their tokens fit, and the first that does not fit and every citing row after
    it answer `over_budget`. No token among the rows taken, no check. A check that
    fails leaves every row taken as `unavailable` and records the degradation
    `citations_unread` for `op`; it fails nothing. `shape` is the budget shape noted
    after a check ran."""
    out: list[ProposalCitationCheck | None] = [None] * len(cited)
    taken: list[tuple[int, Sequence[Mapping[str, Any]]]] = []
    tokens = unread = 0
    full = False
    for n, references in enumerate(cited):
        if references is None:
            out[n] = _UNAVAILABLE
            unread += 1
        if not references:
            continue
        held = sum(len(r["recheck"]) for r in references)
        full = full or tokens + held > citation_pointer.MAX_TOKENS
        if full:
            out[n] = _OVER_BUDGET
        else:
            tokens += held
            taken.append((n, references))
    if unread:
        _note_unread(op, namespace, unread)
    answers: list[Any] = []
    if tokens:
        try:
            answers = await citations.recheck_pointers(
                org, namespace, [r for _, references in taken for r in references]
            )
        except Exception as e:  # noqa: BLE001 — the counts are advice: the listing and the decision stand
            degradations.partial(op, "citations_unread", e)
            log.warning("%s: citations not checked for %s: %s", op, namespace, type(e).__name__)
            for n, _ in taken:
                out[n] = _UNAVAILABLE
            return out
        if shape:
            note_budget_shape(shape)
    at = 0
    for n, references in taken:
        held = sum(len(r["recheck"]) for r in references)
        summary = citation_pointer.summarize(references, answers[at : at + held])
        at += held
        out[n] = ProposalCitationCheck(checked=True, note=citations.NOTE, **summary)
    return out


def _note_unread(op: str, namespace: str, rows: int) -> None:
    """Record `citations_unread` for `rows` listed proposals whose text was not read."""
    which = "1 listed proposal's" if rows == 1 else f"{rows} listed proposals'"
    degradations.partial(op, "citations_unread", f"{which} text was not read")
    log.warning("%s: %s text was not read in %s", op, which, namespace)
