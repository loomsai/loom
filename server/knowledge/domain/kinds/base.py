"""The shapes a native source kind declares: its spec (`KindSpec`), its options
(`OptionSpec`), how stale its copies may get (`KindLag`) and the document a kind's reader
composes (`NativeDocument`). Pure: no I/O. Each kind module builds its `SPEC` from these,
and `server.knowledge.domain.kinds` gathers them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Literal

from server.core.datetimes import parse_iso_aware
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.discussion import ItemMeta, TurnMap
from server.knowledge.domain.source_contract import WORDS, Terms, Word

AuthorKind = Literal["person", "bot", "agent"]
Status = Literal["current", "archived"]
# How a kind holds a capability word: supported, partly, not, or not needed (content
# meant for the whole namespace).
Support = Literal["Y", "P", "N", "-"]
# Where an admission rule is checked: on the listing, before the fetch, or on the fetched
# item, before the write.
Stage = Literal["listing", "fetch"]
CAPABILITY_WORDS: tuple[Word, ...] = WORDS
# The facet tag prefixes every native kind's documents may carry: the month an item was
# created and its author.
FACET_PREFIXES = ("created:", "author:")


@dataclass(frozen=True, slots=True)
class KindLag:
    """How stale a kind's copies may get, in seconds. The deletion and permission bounds are
    the ones the kind declares for those clocks (`source_contract.LagBounds`; a deletion
    bound above the deployment's maximum is cut to it, `source_contract.clamp_deletion`).
    The freshness target is the p95 time from an upstream change to a searchable copy
    (`source_contract.FRESHNESS_TARGET_S`): a reporting target, not the content clock's
    bound, which `source_contract.default_bounds` sets."""

    freshness_target_s: int | None  # None where the source contract sets the kind none
    deletion_s: int
    permissions_s: int | None  # None where copies are shown to the whole namespace


def _same(stored: Any) -> Any:
    return stored


@dataclass(frozen=True, slots=True)
class OptionSpec:
    """One option of a kind, kept in a source's `kind_options`."""

    key: str
    default: Any
    # The value sent, as stored; ValueError for any other.
    parse: Callable[[Any], Any]
    # What the option takes, as the refusal of any other value names it.
    expects: str
    # Refused over MCP: only a person sends it (`Operation.person_fields`).
    person_only: bool = False
    # The migration whose `fleet_at` admits it; 0 for none past the options' own.
    gate: int = 0
    # The stored value as a source's entry answers it.
    answer: Callable[[Any], Any] = _same


@dataclass(frozen=True, slots=True)
class KindSpec:
    kind: str
    item_types: tuple[str, ...]  # the item types a source is configured with
    # The `source_item_type` values the kind's documents carry; '' for a document of none.
    document_item_types: frozenset[str]
    options: tuple[OptionSpec, ...]
    # The document item types tagged `author:<name>` while `author_tags` is unset.
    author_tags_default: frozenset[str]
    # The most the kind's terms let Loom keep (`modes.terms_ceiling` reads it as a rung).
    ceiling: Terms
    # Every word of CAPABILITY_WORDS; a word a kind other than `recording` holds (`Y`,
    # or `P` in part) is one `source_contract.NATIVE_WORDS` declares for it.
    capabilities: Mapping[Word, Support]
    lag: KindLag
    # The facet tag prefixes the kind's documents may carry.
    facet_prefixes: tuple[str, ...]
    # The kind's own tag prefixes, written by its turn alone.
    kind_tag_prefixes: tuple[str, ...]
    # A document's typed origin locator from its address and metadata; None when the
    # address is not the kind's.
    document_id: Callable[[str, Mapping[str, Any]], Mapping[str, str] | None]
    # When a copy at an address was last confirmed current, from the source's sync
    # state detail; None when the state does not say.
    synced_at: Callable[[Mapping[str, Any], str], datetime | None]
    # The admission rule kinds the kind takes, each with the stage it is checked at, and
    # the hook reading a listed record's item meta; empty for a kind that takes none.
    admission: Mapping[str, Stage] = field(default_factory=dict)
    admission_meta: Callable[[Mapping[str, Any]], ItemMeta] | None = None
    # Its items name their authors by an upstream account its turn maps do not key: a
    # person preview cannot find the person's items of the kind by email or upstream id,
    # and answers each such source as `no_author_ids`.
    authors_unkeyed: bool = False


@dataclass(frozen=True, slots=True)
class NativeDocument:
    """One upstream item as a kind's reader composes it, before it is written."""

    source_uri: str
    item_id: str  # the upstream id, stored as metadata `ingested_from`
    title: str
    text: str
    link: str
    tags: tuple[str, ...]  # the kind's own tags, each under one of its kind_tag_prefixes
    revision: str  # the listing's revision key, byte for byte
    ingested_format: str
    modified_at: datetime | None
    created_at: datetime | None  # never the epoch
    author: str  # a display name; '' when unknown; never an email
    author_kind: AuthorKind
    status: Status
    item_type: str  # one of the kind's document_item_types
    turn_map: TurnMap | None
    access: AccessList | None  # None: shown to the whole namespace
    counts: Mapping[str, int]  # what the composition left out, by reason


def capabilities(**held: Support) -> Mapping[Word, Support]:
    """Every capability word, each as `held` names it and `-` otherwise."""
    if unknown := held.keys() - set(CAPABILITY_WORDS):
        raise ValueError(f"not a capability word: {sorted(unknown)[0]}")
    return MappingProxyType({word: held.get(word, "-") for word in CAPABILITY_WORDS})


def by_item_id(key: str) -> Callable[[str, Mapping[str, Any]], Mapping[str, str] | None]:
    """The origin locator of a kind whose address is the store's link: `{key: <the item's
    upstream id>}`, read from metadata `ingested_from`; None without one."""

    def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
        item_id = metadata.get("ingested_from")
        return {key: item_id} if isinstance(item_id, str) and item_id else None

    return document_id


def last_complete(detail: Mapping[str, Any], source_uri: str) -> datetime | None:
    """`synced_at` of a kind without a finer clock: the end of the source's last turn that
    completed with no error (`last_complete_at`), whatever the address."""
    return parse_iso_aware(detail.get("last_complete_at"))


def answer_attested(stored: Any) -> bool | None:
    """An attestation's answer: true once one (`{at, sha256}`) is stored, else None. The
    time and the hash stay in the registry and the audit row."""
    return True if isinstance(stored, Mapping) and stored.get("at") else None


def parse_bool(value: Any) -> bool:
    """An option's boolean as sent; ValueError for any other value."""
    if type(value) is not bool:
        raise ValueError
    return value


# Whether a source's documents are tagged `author:<name>`: every native kind takes it,
# and while it is unset each document item type follows the kind's default.
AUTHOR_TAGS = OptionSpec(key="author_tags", default=None, parse=parse_bool, expects="true or false")

__all__ = [
    "AUTHOR_TAGS",
    "CAPABILITY_WORDS",
    "FACET_PREFIXES",
    "AuthorKind",
    "KindLag",
    "KindSpec",
    "NativeDocument",
    "OptionSpec",
    "Stage",
    "Status",
    "Support",
    "answer_attested",
    "by_item_id",
    "capabilities",
    "last_complete",
    "parse_bool",
]
