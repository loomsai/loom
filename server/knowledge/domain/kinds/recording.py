"""The `recording` kind's spec: its meetings' transcripts, located by meeting id."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    capabilities,
    last_complete,
)
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import meeting_id_of


def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
    """`{instance_id, meeting_id}`: the recorded meeting instance's own id (metadata
    `ingested_from`) and, when the transcript states it, the meeting's; None without the
    instance's id."""
    instance = metadata.get("ingested_from")
    if not isinstance(instance, str) or not instance:
        return None
    meeting = meeting_id_of(metadata, "")
    return {"instance_id": instance, **({"meeting_id": meeting} if meeting else {})}


synced_at = last_complete

SPEC = KindSpec(
    kind="recording",
    item_types=(),
    document_item_types=frozenset({"meeting_transcript"}),
    options=(AUTHOR_TAGS,),
    author_tags_default=frozenset(),
    ceiling=Terms("allowed"),
    # What the reader does: the source contract declares no word for `recording`
    # (`source_contract.NATIVE_WORDS`), so none of these is proven or lifts its mode.
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="P",
        complete_enumeration="P",
        identities="P",
        service_auth="Y",
        live_ops="N",
        revisions="Y",
        subscriptions="N",
    ),
    lag=KindLag(freshness_target_s=None, deletion_s=26 * 3600, permissions_s=None),
    facet_prefixes=FACET_PREFIXES,
    kind_tag_prefixes=(),
    document_id=document_id,
    synced_at=synced_at,
)

__all__ = ["SPEC", "document_id", "synced_at"]
