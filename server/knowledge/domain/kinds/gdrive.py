"""The `gdrive` kind's spec: its files and meeting exports, located by file id."""

from __future__ import annotations

from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    OptionSpec,
    by_item_id,
    capabilities,
    last_complete,
    parse_bool,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import GDRIVE_FORMATS_MIGRATION, ITEM_FIELDS

document_id = by_item_id("file_id")
synced_at = last_complete

# Whether each file's copy ends with its comments. A change requests no pass: a file takes
# it at its next write.
INCLUDE_COMMENTS = OptionSpec(
    key="include_comments",
    default=False,
    parse=parse_bool,
    expects="true or false",
    gate=GDRIVE_FORMATS_MIGRATION,
)

SPEC = KindSpec(
    kind="gdrive",
    item_types=tuple(ITEM_FIELDS["gdrive"]),
    document_item_types=frozenset({"", "meeting_transcript"}),
    options=(AUTHOR_TAGS, INCLUDE_COMMENTS),
    author_tags_default=frozenset(),
    ceiling=Terms("bounded", 30),
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="Y",
        complete_enumeration="Y",
        document_permissions="Y",
        identities="Y",
        service_auth="Y",
        live_ops="Y",
        revisions="Y",
        subscriptions="Y",
    ),
    lag=KindLag(
        freshness_target_s=FRESHNESS_TARGET_S["gdrive"],
        deletion_s=26 * 3600,
        permissions_s=60 * 60,
    ),
    facet_prefixes=FACET_PREFIXES,
    kind_tag_prefixes=(),
    document_id=document_id,
    synced_at=synced_at,
)

__all__ = ["INCLUDE_COMMENTS", "SPEC", "document_id", "synced_at"]
