"""Row builders for `loom.item_links`, `loom.address_aliases` and `loom.item_derivations`
(docs/architecture/links.md#tables-and-keys). `loom.item_link_ends` and
`loom.address_alias_owners` are written by their materialized views only. The table names
are `server.knowledge.domain.item_links`', which the erasure shares.

A builder takes the owner (`ItemRef`) and the writer's identity (`Writer`) apart, and
every version from its caller in nanoseconds: no builder reads the clock.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final, Literal

from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import (
    AliasReason,
    DerivationCounts,
    ItemRef,
    LinkAssertion,
    Writer,
)

# Every column of each table, in schema order.
LINK_COLUMNS: Final = (
    "org",
    "namespace",
    "owner_uri",
    "asserter",
    "relation",
    "from_address",
    "to_address",
    "from_key",
    "to_key",
    "basis",
    "authority",
    "authority_rule",
    "attributes",
    "valid_from",
    "valid_to",
    "asserted_revision",
    "asserted_at",
    "removed",
    "removed_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "version",
)
ALIAS_COLUMNS: Final = (
    "org",
    "alias_key",
    "namespace",
    "canonical_address",
    "owner_uri",
    "alias_address",
    "reason",
    "source_name",
    "asserted_revision",
    "asserted_at",
    "removed",
    "removed_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "version",
)
DERIVATION_COLUMNS: Final = (
    "org",
    "namespace",
    "source_uri",
    "source_name",
    "revision",
    "content_sha256",
    "profile_version",
    "profile_digest",
    "state",
    "links_written",
    "links_retracted",
    "links_invalid",
    "links_refused",
    "links_capped",
    "matches_dropped",
    "facets_written",
    "facets_dropped",
    "counts",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "version",
)
# The open validity and the "not removed" time: the columns' zero.
_EPOCH: Final = datetime(1970, 1, 1)


def _identity(writer: Writer) -> dict[str, str]:
    return {
        "agent": writer.agent,
        "user_id": writer.user_id,
        "session_id": writer.session_id,
        "actor": writer.actor,
    }


def _removal(removed_at: datetime | None) -> dict[str, Any]:
    return {"removed": int(removed_at is not None), "removed_at": removed_at or _EPOCH}


def link_row(
    item: ItemRef,
    a: LinkAssertion,
    writer: Writer,
    *,
    asserted_at: datetime,
    version: int,
    removed_at: datetime | None = None,
) -> dict[str, Any]:
    """One version of `a` owned by `item`, a tombstone with `removed_at`. ValueError for
    an end address that is not canonical."""
    for address in (a.from_address, a.to_address):
        if canonical(address) != address:
            raise ValueError("address_not_canonical")
    return {
        "org": item.org,
        "namespace": item.namespace,
        "owner_uri": item.owner_uri,
        "asserter": a.asserter,
        "relation": a.relation,
        "from_address": a.from_address,
        "to_address": a.to_address,
        "from_key": key(item.org, a.from_address),
        "to_key": key(item.org, a.to_address),
        "basis": str(a.basis),
        "authority": str(a.authority),
        "authority_rule": a.authority_rule,
        "attributes": dict(a.attributes),
        "valid_from": a.valid_from or _EPOCH,
        "valid_to": a.valid_to or _EPOCH,
        "asserted_revision": item.revision,
        "asserted_at": asserted_at,
        **_removal(removed_at),
        **_identity(writer),
        "source_class": writer.source_class,
        "version": version,
    }


def alias_row(
    item: ItemRef,
    writer: Writer,
    *,
    alias_address: str,
    canonical_address: str,
    reason: AliasReason,
    asserted_at: datetime,
    version: int,
    removed_at: datetime | None = None,
) -> dict[str, Any]:
    """One version of the alias `alias_address` -> `canonical_address` that `item`
    asserts, a tombstone with `removed_at`; `address_alias_owners` gets its copy through
    its view. ValueError for a `canonical_address` that is not canonical: a user erasure
    finds a mapping to the user's person entity by its exact address."""
    if canonical(canonical_address) != canonical_address:
        raise ValueError("address_not_canonical")
    return {
        "org": item.org,
        "alias_key": key(item.org, alias_address),
        "namespace": item.namespace,
        "canonical_address": canonical_address,
        "owner_uri": item.owner_uri,
        "alias_address": alias_address,
        "reason": str(reason),
        "source_name": item.source_name,
        "asserted_revision": item.revision,
        "asserted_at": asserted_at,
        **_removal(removed_at),
        **_identity(writer),
        "source_class": writer.source_class,
        "version": version,
    }


def derivation_row(
    item: ItemRef,
    writer: Writer,
    *,
    content_sha256: str,
    profile_version: int,
    profile_digest: str,
    state: Literal["current", "retracted", "pending"],
    counts: DerivationCounts,
    version: int,
) -> dict[str, Any]:
    """The derivation record of `item` at its revision, with `writer`'s identity tuple
    and `actor`; the record stores no `source_class`."""
    return {
        "org": item.org,
        "namespace": item.namespace,
        "source_uri": item.owner_uri,
        "source_name": item.source_name,
        "revision": item.revision,
        "content_sha256": content_sha256,
        "profile_version": profile_version,
        "profile_digest": profile_digest,
        "state": state,
        "links_written": counts.links_written,
        "links_retracted": counts.links_retracted,
        "links_invalid": counts.links_invalid,
        "links_refused": counts.links_refused,
        "links_capped": counts.links_capped,
        "matches_dropped": counts.matches_dropped,
        "facets_written": counts.facets_written,
        "facets_dropped": counts.facets_dropped,
        "counts": dict(counts.counts),
        **_identity(writer),
        "version": version,
    }
