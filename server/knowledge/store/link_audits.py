"""`loom.link_audit_labels`: audit samples of a source's reference extractors and their
labels, keyed by the extractor version a precision bound is computed over
(docs/architecture/links.md#tables-and-keys).
"""

from __future__ import annotations

from typing import Final

# Every column of loom.link_audit_labels, in schema order.
COLUMNS: Final = (
    "org",
    "namespace",
    "source_name",
    "extractor_id",
    "extractor_version",
    "sample_id",
    "owner_namespace",
    "owner_uri",
    "owner_revision",
    "relation",
    "from_address",
    "to_address",
    "span_start",
    "span_end",
    "label",
    "labelled_at",
    "removed",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "version",
)
