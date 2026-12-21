"""The `linear` kind's spec: its projects' documents, located by document id."""

from __future__ import annotations

from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    by_item_id,
    capabilities,
    last_complete,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import ITEM_FIELDS

document_id = by_item_id("id")
synced_at = last_complete

SPEC = KindSpec(
    kind="linear",
    item_types=tuple(ITEM_FIELDS["linear"]),
    document_item_types=frozenset({""}),
    options=(AUTHOR_TAGS,),
    author_tags_default=frozenset(),
    ceiling=Terms("allowed"),
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="Y",
        complete_enumeration="Y",
        document_permissions="Y",
        identities="P",
        service_auth="Y",
        live_ops="Y",
        revisions="Y",
        subscriptions="Y",
    ),
    lag=KindLag(
        freshness_target_s=FRESHNESS_TARGET_S["linear"],
        deletion_s=26 * 3600,
        permissions_s=60 * 60,
    ),
    facet_prefixes=FACET_PREFIXES,
    kind_tag_prefixes=(),
    document_id=document_id,
    synced_at=synced_at,
    authors_unkeyed=True,
)

__all__ = ["SPEC", "document_id", "synced_at"]
