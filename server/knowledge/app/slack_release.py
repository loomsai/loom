"""What a released legal hold lets go of a `slack` source's documents
(docs/architecture/document-sources.md, "A Slack source"; docs/architecture/legal-holds.md,
"The release leg").

Registered at import for the release leg of `knowledge_source_governance`
(`hold_release.EVALUATOR_MODULES`):

- `store_deleted`: every record is removed. Each was written on two Slack answers that
  the message, thread or channel is gone, and Slack never brings one back.
- `channel_change`: a document kept while its channel was private or shared with another
  organisation is removed, unless the channel was read again after the change was seen
  (its `read_from` later than the entry's `stopped_at`): the Read again probe answers
  only for a public, unshared channel whose members were told again, so the document is
  kept and the next walk rewrites it. Without that proof it is removed: consent first.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from server.core.ch import sequential_reads
from server.knowledge.app import document_state, hold_release
from server.knowledge.app.hold_release import Verdict
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import KnowledgeSource, json_object
from server.knowledge.store import sources as sources_store

log = logging.getLogger(__name__)

_STILL_STOPPED = ("channel_private", "channel_external")


async def store_deleted(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, Verdict]:
    """Remove every record: Slack answered twice that each item is gone. No request."""
    return {r.removal_id: "remove" for r in removals}


async def channel_change(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, Verdict]:
    """Remove each record's document, or keep it (`cancel`) when its channel was read
    again after the change; `keep` (asked next pass) when the state cannot be read."""
    if src is None or not src.active or src.kind != "slack":
        return {r.removal_id: "remove" for r in removals}
    try:
        with sequential_reads():
            states = await sources_store.read_states(
                src.org, src.namespace, {src.name: src.source_id}
            )
    except Exception as e:  # noqa: BLE001 — an unread sync state decides nothing; the leg asks again next pass
        log.warning("slack channel_change release: sync state unread: %s", type(e).__name__)
        return {r.removal_id: "keep" for r in removals}
    detail = json_object((states.get(src.name) or {}).get("detail", ""))
    raw = detail.get("slack_channels")
    entries: dict[str, Any] = raw if isinstance(raw, dict) else {}
    items = {str(i.get("id") or ""): i for i in src.items}
    verdicts = {r.removal_id: _verdict(r, items, entries) for r in removals}
    return await _heads_checked(src, removals, verdicts)


def _verdict(r: Removal, items: dict[str, Any], entries: dict[str, Any]) -> Verdict:
    a = slack_domain.parse_address(r.source_uri)
    item = items.get(a.channel_id) if a is not None else None
    if a is None or item is None:
        return "remove"  # the channel left the source
    raw = entries.get(a.channel_id)
    entry = raw if isinstance(raw, dict) else {}
    read_from = str(item.get("read_from") or "")
    if entry.get("read_from") == read_from and entry.get("status") in _STILL_STOPPED:
        return "remove"  # still stopped
    again, stopped = slack_domain.aware(read_from), slack_domain.aware(entry.get("stopped_at"))
    if again is not None and stopped is not None and again > stopped:
        return "cancel"  # read again, and probed public and unshared, after the change
    return "remove"  # no proof: consent first


async def _heads_checked(
    src: KnowledgeSource, removals: Sequence[Removal], verdicts: dict[str, Verdict]
) -> dict[str, Verdict]:
    """A would-be cancel whose document is no longer live is removed instead; all of
    them are kept when the heads cannot be read."""
    cancels = [r for r in removals if verdicts[r.removal_id] == "cancel"]
    if not cancels:
        return verdicts
    try:
        heads = await document_state.head_facts(
            src.org, src.namespace, [r.source_uri for r in cancels]
        )
    except Exception as e:  # noqa: BLE001 — an unread head decides nothing; the leg asks again next pass
        log.warning("slack channel_change release: heads unread: %s", type(e).__name__)
        return {**verdicts, **{r.removal_id: "keep" for r in cancels}}
    for r in cancels:
        head = heads.get(r.source_uri)
        if head is None or head.deleted:
            verdicts[r.removal_id] = "remove"
    return verdicts


hold_release.register("slack", "store_deleted", store_deleted)
hold_release.register("slack", "channel_change", channel_change)


__all__ = ["channel_change", "store_deleted"]
