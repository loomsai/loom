"""`reviewed_only`: a search serves only memory rows a person other than their writer
attested at their current content, and a decision the extractor mined whose current
content is a reviewer's correction that they confirmed in the same review.

The legs narrow their scan to rows whose search copy carries a live attestation, a
superset: a process's attestation and a writer's own set that flag too. The check here
decides, on the head of each row, before the page is cut and on every later page. A
decision under the extractor's identity whose head fails only because its attestation
is its writer's own is read against its review records and its version history once per
check (S-R5): it passes when the extractor wrote its first version and its content is
the writer's correction. A person's first version of a decision they recorded names
them, under whatever identity they wrote it, so its writer cannot correct it and pass
alone. The check fails closed: a row the read did not return, and every row of a read
that failed, is dropped. A row that passes is stamped; `keep_stamped` serves no hit
without the stamp, so a stage that adds rows after the cut cannot pass the filter.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

from server.core.errors import ValidationError
from server.core.hashing import hash_text
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.search.context import SearchContext
from server.memory.app.search.pg_validation import doc_key
from server.memory.app.search_tag_filter import tagged_row_hit
from server.memory.domain import trust
from server.memory.domain.copy_rules import served_reviewed
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.search_types import is_shared_row, names_row
from server.memory.store import decision_reviews
from server.memory.store.reads import guidance_heads
from server.memory.store.rows import IdentityKey
from server.observability import degradations

log = logging.getLogger(__name__)


def refuse_combinations(input: MemorySearchInput) -> None:
    """Refuse the fields `reviewed_only` cannot hold beside it, by name: a time field
    (the check reads current reviews), the tiers that place rows outside the ranked pool,
    the bodies that serve document units, and a search without the memory leg."""
    if not input.reviewed_only:
        return
    # A value the namespace's retrieval defaults filled is named as such: the caller sent none.
    by_default = "bodies" in input._namespace_defaults_applied
    bodies = f'bodies "{input.bodies}"' + (
        ' (the namespace\'s retrieval default; send bodies "full")' if by_default else ""
    )
    refused = {
        "as_of": input.as_of is not None,
        "known_as_of": input.known_as_of is not None,
        "recent_first": input.recent_first > 0,
        "anchor_first": input.anchor_first > 0,
        bodies: input.bodies in ("unit", "source"),
        "legs without memory": input.legs is not None and "memory" not in input.legs,
    }
    for field, sent in refused.items():
        if sent:
            raise ValidationError(f"reviewed_only cannot be combined with {field}")


def head_passes(head: dict[str, Any] | None) -> bool:
    """Whether the head `guidance_heads` read for a row passes the rule
    (`copy_rules.served_reviewed`); a row with no head does not."""
    if head is None:
        return False
    return served_reviewed(
        SimpleNamespace(
            tombstoned_at=head.get("tombstoned_at"),
            status=str(head.get("status") or ""),
            actor=str(head.get("actor") or ""),
            verified_by=str(head.get("verified_by") or ""),
            verified_sha256=hash_text(head.get("verified_sha256")),
            content_sha256=hash_text(head.get("content_sha256")),
        )
    )


def corrected_candidate(hit: _MemorySearchHit, key: IdentityKey, head: dict[str, Any]) -> bool:
    """Whether a decision's head fails the rule only because the person who attests it is
    its writer, under the extractor's identity (`lineage.EXTRACTOR_AGENT`, no user or
    session): it passes once the writer is not counted. Such a head is served when the
    extractor wrote the row's first version and its content is that person's correction
    (`decision_reviews.corrected_in_review`)."""
    return (
        hit.memory_type == "decision"
        and key[2:5] == (EXTRACTOR_AGENT, "-", "-")
        and not head_passes(head)
        and head_passes(head | {"actor": ""})
    )


def stored_row_hit(hit: _MemorySearchHit) -> bool:
    """Whether a hit is a row of `loom.memory` a check by its head can read: its leg read
    the row's identity, and it is no chunk, digest, summary, computed row or shared copy."""
    return names_row(hit) and tagged_row_hit(hit) and not is_shared_row(hit)


async def enforce_reviewed_only(
    hits: list[_MemorySearchHit], input: MemorySearchInput, work: dict[str, Any]
) -> list[_MemorySearchHit]:
    """The hits of `hits` that pass the rule, in their order, each stamped `_reviewed`.
    One keyed read of the heads of the whole list, each row keyed by its own namespace;
    `work["review_filter_dropped"]` counts what was dropped. A read that fails drops every
    row and names `review_check_rows_dropped` in `degraded`."""
    keys: dict[int, IdentityKey] = {
        i: (input.org, *doc_key(hit, input.namespace))
        for i, hit in enumerate(hits)
        if stored_row_hit(hit)
    }
    heads: dict[IdentityKey, dict[str, Any]] = {}
    if keys:
        try:
            heads = await guidance_heads(sorted(set(keys.values())))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — a failed review read must drop the rows, not serve them
            degradations.partial("memory.search", "review_check_rows_dropped", e)
            log.warning("memory.search: review check unread, %d rows dropped", len(keys))
    corrected = await _corrected(input.org, hits, keys, heads)
    kept = []
    for i, key in keys.items():
        if head_passes(heads.get(key)) or i in corrected:
            hits[i]._reviewed = True
            kept.append(hits[i])
    work["review_filter_dropped"] = int(work.get("review_filter_dropped", 0)) + (
        len(hits) - len(kept)
    )
    return kept


async def _corrected(
    org: str,
    hits: list[_MemorySearchHit],
    keys: dict[int, IdentityKey],
    heads: dict[IdentityKey, dict[str, Any]],
) -> set[int]:
    """The indexes of the hits whose head is the correction of the person who attests it
    (`corrected_candidate`, S-R5). A read that fails drops them and names
    `review_check_rows_dropped` in `degraded`."""
    candidates: dict[int, decision_reviews.Correction] = {}
    for i, key in keys.items():
        head = heads.get(key)
        if head is not None and corrected_candidate(hits[i], key, head):
            candidates[i] = decision_reviews.Correction(
                namespace=key[1],
                memory_key=key[5],
                memory_id=str(head.get("memory_id") or ""),
                actor=trust.fold_principal(str(head.get("verified_by") or "")),
                content_sha256=hash_text(head.get("content_sha256")),
            )
    if not candidates:
        return set()
    try:
        found = await decision_reviews.corrected_in_review(org, list(candidates.values()))
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 — a failed review read must drop the rows, not serve them
        degradations.partial("memory.search", "review_check_rows_dropped", e)
        log.warning("memory.search: correction check unread, %d rows dropped", len(candidates))
        return set()
    return {i for i, c in candidates.items() if c.memory_id in found}


def keep_stamped(ctx: SearchContext, hits: list[_MemorySearchHit]) -> list[_MemorySearchHit]:
    """`hits` without the rows the check did not stamp, which a stage added after it ran;
    the parked tail and the reader's order lose them too."""
    kept = [h for h in hits if h._reviewed]
    ctx.page_tail = [h for h in ctx.page_tail if h._reviewed]
    ctx.reader_order = [h for h in ctx.reader_order if h._reviewed]
    if dropped := len(hits) - len(kept):
        work = ctx.actual_work
        work["review_filter_dropped"] = int(work.get("review_filter_dropped", 0)) + dropped
    return kept
