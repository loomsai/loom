"""Whether a definition memory.search served is disputed, and the other claims of its name.

A served definition is compared with the other live namespace-wide definitions of the
namespace the search addresses, by the read `memory.definitions.disputes` makes
(`disputes_holding`), for the keys this response served. Nothing is stored: the mark is
derived at each response, a later page's when that page is served.

A hit reads `none` only on proof: the revision it served is the claim that was compared
and the namespace's definitions were all located. Every other outcome is `unknown`.

A search that keeps reviewed rows only serves another claim's body only when a person
other than its writer attested the claim's current content; any other claim is listed
without its body and the object reads `incomplete`.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.identity.app.request_scope import request_scope
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit

# The module, not its names: it imports this package, which may be loading it.
from server.memory.app import definition_disputes, read_receipts
from server.memory.domain.copy_rules import verified_by_another
from server.memory.domain.definition_disputes import (
    ALLOWED,
    ALTERNATIVES,
    BOTH_STAND,
    SUSPECTED,
    Claim,
    State,
)
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.search_types import is_shared_row
from server.memory.domain.use_guidance import (
    DISPUTE_NAMES,
    OTHER_BODY_CHARS,
    OTHER_CLAIMS,
    RESPONSE_BODIES,
    DefinitionDisputeDetail,
    Dispute,
    OtherClaim,
    with_dispute,
)
from server.memory.store.rows import MemoryRow
from server.observability import degradations

if TYPE_CHECKING:
    from server.memory.app.definition_disputes import KeyDisputes

log = logging.getLogger(__name__)

_NAMESPACE_WIDE = ("-", "-", "-")
# The deadline of a response's guidance reads, the mark among them. A mark that misses
# it reads `unknown`.
# not a setting: a share of one search's time, kept well under the search's own deadline
MARK_TIMEOUT_S = 0.2


@dataclass(frozen=True)
class Mark:
    """What one hit's guidance says about its definition's dispute."""

    dispute: Dispute
    detail: DefinitionDisputeDetail | None = None
    # The heads of the other claims `detail` lists: rows this read served.
    heads: tuple[MemoryRow, ...] = ()


def _copy(hit: _MemorySearchHit) -> bool:
    return bool(hit.governed) or is_shared_row(hit)


def _definition_hit(input: MemorySearchInput, hit: _MemorySearchHit) -> bool:
    """Whether `hit` is a definition the namespace compares: a whole fact row of the
    addressed namespace, governed, shared or saved for the whole namespace."""
    return (
        hit.source in ("fact", "anchor")
        and hit._row_chunk is None
        and not hit._chunk_typed
        and hit.memory_type == DEFINITION
        and hit.memory_key.startswith(DEFINITION_KEY_PREFIX)
        and (hit.namespace or input.namespace) == input.namespace
        and (_copy(hit) or hit._row_identity == _NAMESPACE_WIDE)
    )


async def read_marks(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    served_versions: dict[int, int],
    *,
    timeout_s: float,
    reviewed_only: bool = False,
) -> dict[int, Mark]:
    """The mark of each definition hit, by its index in `hits`; a hit with none reads
    `unknown`. `served_versions` holds, by index, the version of the head whose body a
    hit served. Never raises: a failed or late read marks nothing and notes it. No
    statement runs for a search that served no definition hit, nor for a token narrowed
    to one user or session, which is shown no other claim. `reviewed_only` is set for a
    page of a search that kept reviewed rows only, whatever the page's own call sends:
    the marks then carry no body of a claim whose review is not confirmed, as under
    `input.reviewed_only`."""
    wanted = {
        i: hit.memory_key
        for i, hit in enumerate(hits)
        if _definition_hit(input, hit) and (_copy(hit) or i in served_versions)
    }
    if not wanted or request_scope().narrowed:
        return {}
    try:
        found = await asyncio.wait_for(
            definition_disputes.disputes_holding(
                input.org, input.namespace, set(wanted.values()), timeout_s=timeout_s
            ),
            timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 — an unread mark leaves its hits at unknown
        degradations.partial("use_guidance", "dispute_mark_unread", exc)
        log.debug("Search dispute mark unavailable: %s", type(exc).__name__)
        return {}
    marks: dict[int, Mark] = {}
    bodies = RESPONSE_BODIES
    reviewed = input.reviewed_only or reviewed_only
    for i, key in wanted.items():
        mark = _mark(hits[i], key, served_versions.get(i), found, bodies, reviewed)
        if mark is not None:
            marks[i] = mark
            if mark.detail is not None:
                bodies -= sum(1 for other in mark.detail.others if other.body is not None)
    return marks


def apply_marks(hits: list[_MemorySearchHit], marks: dict[int, Mark]) -> None:
    """Decide each marked hit's guidance again with its mark, and note the other claims
    it now carries as rows this read served."""
    for i, mark in marks.items():
        guidance = hits[i].use_guidance
        if guidance is None:
            continue
        hits[i].use_guidance = with_dispute(guidance, mark.dispute, mark.detail)
        for head in mark.heads:
            read_receipts.note_row(head)


def _served_claim(hit: _MemorySearchHit, served_version: int | None, claim: Claim) -> bool:
    """Whether the revision `hit` served is `claim`: a copy by the hash of its value, a
    row saved for the namespace by the version of the head that holds its body."""
    if hit.governed:
        return bool(hit._claim_sha256) and hit._claim_sha256 == claim.content_sha256
    if is_shared_row(hit):
        digest = hit._guidance_content_sha256
        return bool(digest) and digest == claim.content_sha256
    return served_version is not None and served_version == claim.version


def _mark(
    hit: _MemorySearchHit,
    key: str,
    served_version: int | None,
    found: KeyDisputes,
    bodies: int,
    reviewed_only: bool,
) -> Mark | None:
    """The mark of one definition hit, or None for `unknown`. `bodies` is how many more
    claim bodies the response may carry. Under `reviewed_only` a claim keeps its body
    only when another person attested its head's current content."""
    entry = found.claims.get(key)
    if key in found.unread or entry is None or not _served_claim(hit, served_version, entry[0]):
        return None
    mine = [(d, state) for d, state in found.disputes if any(c.memory_key == key for c in d.claims)]
    if not mine:
        return None if found.capped else Mark("none")
    others = {c.memory_key: c for d, _ in mine for c in d.claims if c.memory_key != key}
    listed: list[OtherClaim] = []
    cut = False
    for other_key in sorted(others)[:OTHER_CLAIMS]:
        claim, head = found.claims[other_key]
        body = claim.body
        if body is not None and reviewed_only and not verified_by_another(head):
            cut = True
            body = None
        if body is not None and (bodies <= 0 or len(body) > OTHER_BODY_CHARS):
            cut = True
            body = body[:OTHER_BODY_CHARS] if bodies > 0 else None
        if body is not None:
            bodies -= 1
        listed.append(
            OtherClaim(
                memory_key=claim.memory_key,
                memory_id=claim.memory_id,
                version=claim.version,
                content_sha256=claim.content_sha256,
                actor=head.actor,
                term=claim.term,
                applies_to=dict(claim.applies_to),
                body=body,
            )
        )
    state = _state([state for _, state in mine])
    detail = DefinitionDisputeDetail(
        state=state,
        names=sorted({n for d, _ in mine for n in d.names})[:DISPUTE_NAMES],
        applies_to=dict(entry[0].applies_to),
        others=listed,
        incomplete=cut or len(others) > OTHER_CLAIMS or found.capped or found.moved(key),
    )
    return Mark(
        "none" if state in BOTH_STAND else "unresolved",
        detail,
        tuple(found.claims[o.memory_key][1] for o in listed),
    )


def _state(states: list[State]) -> State:
    """The state one object serves for a key in several disputes: the worst of them."""
    if SUSPECTED in states:
        return SUSPECTED
    open_states = [s for s in states if s not in BOTH_STAND]
    if open_states:
        return open_states[0]
    return ALLOWED if ALLOWED in states else ALTERNATIVES
