"""Which knowledge.list filters combine (FR-43). Pure: no I/O.

`delimiter` lists one folder in path order. A filter that orders the list another way or
selects by marks, the decisions a document rests on, drafts, protection, properties or
hidden text does not combine with it; every other filter combines with every other one
and with the cursor. `deleted_only` lists one namespace's deleted documents by deletion
time, so only the scope, the page, the projection and `uri_prefix` combine with it."""

from __future__ import annotations

from collections.abc import Collection

# The fields whose value, when not the default, refuses `delimiter`, in the order a fault
# names them. Each change that adds such a knowledge.list field appends it here.
DELIMITER_EXCLUSIVE: tuple[str, ...] = (
    "order",
    "property_equals",
    "stale",
    "mine",
    "repo",
    "holds_hidden_text",
    "hidden_not_checked",
    "has_open_draft",
    "my_drafts",
    "protected",
    "cause",
    "rests_on",
)

# The fields whose value, when not the default, refuses `deleted_only`, in the order a
# fault names them. A deleted-documents page is ordered by deletion time and reads one
# namespace's tombstones, so no other selection or order applies. Each change that adds
# a knowledge.list field appends it here (or says why it combines).
DELETED_ONLY_EXCLUSIVE: tuple[str, ...] = (
    "include_superseded",
    "delimiter",
    "namespaces",
    "tags",
    "tags_every",
    "tags_none",
    "since",
    "until",
    "property_equals",
    "order",
    "exclude_replaced",
    "has_open_draft",
    "my_drafts",
    "protected",
    "stale",
    "repo",
    "mine",
    "holds_hidden_text",
    "hidden_not_checked",
    "cause",
    "rests_on",
)
# The fields a `deleted_only` page applies: the scope, the page, the projection, the reply
# budget, and `uri_prefix`, which finds one document's tombstone by its address (a prefix
# of the table's sort key, so it narrows the read without changing the order).
# Every KnowledgeListInput field is in exactly one of the two tuples
# (tests/unit/test_list_filters.py census).
DELETED_ONLY_COMPATIBLE: tuple[str, ...] = (
    "org",
    "namespace",
    "uri_prefix",
    "limit",
    "cursor",
    "fields",
    "deleted_only",
    "reply_chars",
)

ONE_FOLDER = "delimiter lists one folder: send at most one uri_prefix"


def combination_fault(fields_set: Collection[str]) -> tuple[str, str] | None:
    """("deleted_only", <field>) for the first field of DELETED_ONLY_EXCLUSIVE in
    `fields_set` when it holds "deleted_only"; else ("delimiter", <field>) for the first
    field of DELIMITER_EXCLUSIVE when it holds "delimiter"; None otherwise. `fields_set`
    names the request's fields that hold a value other than their default."""
    for flag, exclusive in (
        ("deleted_only", DELETED_ONLY_EXCLUSIVE),
        ("delimiter", DELIMITER_EXCLUSIVE),
    ):
        if flag in fields_set:
            hit = next((name for name in exclusive if name in fields_set), None)
            if hit is not None:
                return (flag, hit)
    return None


def combination_message(a: str, b: str) -> str:
    """The refusal's sentence: it names the two filters."""
    return f"{a} does not combine with {b}: send one of them"


__all__ = [
    "DELETED_ONLY_COMPATIBLE",
    "DELETED_ONLY_EXCLUSIVE",
    "DELIMITER_EXCLUSIVE",
    "ONE_FOLDER",
    "combination_fault",
    "combination_message",
]
