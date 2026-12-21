"""Links between items as values: what an assertion holds, the item that owns it, the
identity of the writer, and the asserter grammar that names who stated a link
(docs/architecture/links.md#tables-and-keys).

A link is an owned, typed assertion `(relation, from, to, basis, authority, asserter)`
of one item, the owner. Each row carries the owner (`ItemRef`) and the identity of the
writer (`Writer`). An asserter names one rule of one source, or one declarer:

| Asserter                                  | Who states it                             |
| ----------------------------------------- | ----------------------------------------- |
| `field:<metadata field>`                  | a declared field of the item              |
| `stated:text`                             | an address written in the item's text     |
| `extractor:<source key>/<id>@<version>`   | a source's reference extractor            |
| `block:<source key>/<block id>@<version>` | a source's machine block                  |
| `board:<id>`                              | a board the item is on                    |
| `person:<folded principal>`               | a person                                  |
| `agent:<actor>`                           | an agent                                  |

The source key is the source's name for a namespace source and its id for a mirrored
one, so `(owner namespace, asserter)` names one rule version of one source.

The table names, their keys and the end-row fragments (`END_AS_LINK`, `END_KEY_IN`) are
here, not in the store, so the erasure's store layer, which may import another plane's
domain layer only, shares them.

Pure: no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Literal

from server.memory.domain.trust import fold_principal

# schemas/migrations/317_item_links.sql: the tables. Link writes gate on a later
# migration of their own.
LINK_STORE_MIGRATION: Final = 317
ASSERTER_CHARS_MAX: Final = 256  # not a setting: the stored asserter bound
LINK_TABLE: Final = "loom.item_links"
ENDS_TABLE: Final = "loom.item_link_ends"
ALIAS_TABLE: Final = "loom.address_aliases"
ALIAS_OWNERS_TABLE: Final = "loom.address_alias_owners"
DERIVATION_TABLE: Final = "loom.item_derivations"
FACET_TABLE: Final = "loom.document_facets"
FACET_ITEMS_TABLE: Final = "loom.document_facet_items"
AUDIT_TABLE: Final = "loom.link_audit_labels"
STATED_ASSERTER: Final = "stated:text"
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")
# An asserter entry that ends in one of these owns every asserter it starts.
_PREFIX_ENDS: Final = (":", "/", "@")
_SOURCE_KINDS: Final = frozenset({"field", "stated", "extractor", "block", "board"})


@dataclass(frozen=True, slots=True)
class TableKey:
    """The columns after org that make one row per key of a table (every version of a
    key shares them), with their types as a bound list of keys takes them."""

    columns: tuple[str, ...]
    types: tuple[str, ...]

    @property
    def sql(self) -> str:
        """The key as a tuple expression."""
        return f"({', '.join(self.columns)})"

    @property
    def array_type(self) -> str:
        """The type of a bound list of keys."""
        return f"Array(Tuple({', '.join(self.types)}))"

    def typed(self, value: Sequence[Any]) -> tuple[Any, ...]:
        """A key as read, typed as it is bound: a JSON reader answers a UInt64 as text."""
        return tuple(
            int(v) if t.startswith("UInt") else str(v)
            for v, t in zip(value, self.types, strict=True)
        )


_S = "String"
LINK_KEY: Final = TableKey(
    ("namespace", "owner_uri", "asserter", "relation", "to_key", "from_key"),
    (_S, _S, _S, _S, "UInt64", "UInt64"),
)
# address_aliases' key, which address_alias_owners holds in another order.
ALIAS_KEY: Final = TableKey(
    ("alias_key", "namespace", "canonical_address", "owner_uri"), ("UInt64", _S, _S, _S)
)
# document_facets' key, which document_facet_items holds in another order.
FACET_KEY: Final = TableKey(("namespace", "field", "value", "source_uri"), (_S, _S, _S, _S))
DERIVATION_KEY: Final = TableKey(("namespace", "source_uri"), (_S, _S))
AUDIT_KEY: Final = TableKey(
    ("namespace", "source_name", "extractor_id", "extractor_version", "sample_id"),
    (_S, _S, _S, "UInt32", _S),
)
# LINK_KEY read off an end row: an out row's end is the link's from-end. The erasure's
# user step and the purge below a floor both bind it.
END_AS_LINK: Final = (
    "(namespace, owner_uri, asserter, relation, "
    "if(direction = 'out', other_key, end_key), if(direction = 'out', end_key, other_key))"
)
# The end rows' sort key starts with end_key, so a statement on the end rows of some links
# binds their address keys too (`link_ends`), beside END_AS_LINK: what prunes its read.
END_KEY_IN: Final = "end_key IN {ends:Array(UInt64)}"
_END_KEYS_AT: Final = (LINK_KEY.columns.index("to_key"), LINK_KEY.columns.index("from_key"))


class Basis(StrEnum):
    """How a link was stated."""

    DECLARED = "declared"
    STATED = "stated"
    INFERRED = "inferred"
    DECIDED = "decided"


class Authority(StrEnum):
    """How far a link is trusted."""

    STRONG = "strong"
    LEAD = "lead"


class AliasReason(StrEnum):
    """Why an alias names an item."""

    MOVED = "moved"
    LOOKUP_FORM = "lookup_form"
    EXTERNAL_KEY = "external_key"


AsserterKind = Literal["source", "person", "agent"]
# The asserter entries a writer owns: one entry, or several (`owns`).
AsserterClass = str | tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LinkAssertion:
    """One link an owner states. Both addresses are canonical (`addresses.canonical`):
    the row builder refuses another form. `ceiling` "lead" keeps the link a lead whatever
    its relation's authority class; it is not stored."""

    relation: str
    from_address: str
    to_address: str
    basis: Basis
    authority: Authority
    asserter: str
    attributes: Mapping[str, str] = field(default_factory=dict, hash=False)
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    authority_rule: str = ""
    ceiling: Literal["", "lead"] = ""


@dataclass(frozen=True, slots=True)
class ItemRef:
    """The item a write is for, its owner; the identity is the `Writer`'s."""

    org: str
    namespace: str
    # the stored address, a mirrored copy's suffix kept; '' for a source-level alias
    owner_uri: str
    revision: int
    # the source key: the source's name, or its id when mirrored; '' for a pushed item
    source_name: str = ""
    # the namespace whose registry and profile govern the item; '' = `namespace`
    registry_namespace: str = ""


@dataclass(frozen=True, slots=True)
class Writer:
    """The identity tuple every written row carries, with `actor` from
    `provenance.writer_actor()` (or the worker's) and `source_class` from
    `provenance.source_class_for(...)`. A derivation record stores no `source_class`:
    `loom.item_derivations` has no such column, so its row keeps the identity tuple and
    `actor` only."""

    actor: str
    source_class: str
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"


@dataclass(frozen=True, slots=True)
class DerivationCounts:
    """What one derivation of an item wrote and dropped, as its record stores it."""

    links_written: int = 0
    links_retracted: int = 0
    links_invalid: int = 0
    links_refused: int = 0
    links_capped: int = 0
    matches_dropped: int = 0
    facets_written: int = 0
    facets_dropped: int = 0
    counts: Mapping[str, int] = field(default_factory=dict, hash=False)


def owns(asserter: str, cls: AsserterClass) -> bool:
    """Whether a writer whose class is `cls` owns `asserter`. An entry ending in `:`, `/`
    or `@` owns every asserter it starts; any other entry owns exactly that asserter, so
    `board:o/7` never owns `board:o/70` and `person:alice` never `person:alice2`. The
    same rule in SQL: arrayExists(p -> if(match(p, '[:/@]$'), startsWith(asserter, p),
    asserter = p), {prefixes:Array(String)})."""
    entries = (cls,) if isinstance(cls, str) else cls
    return any(
        asserter.startswith(e) if e.endswith(_PREFIX_ENDS) else asserter == e for e in entries
    )


def link_ends(keys: Iterable[Sequence[Any]]) -> list[int]:
    """The address keys at both ends of each link key (LINK_KEY) of `keys`, which
    END_KEY_IN binds."""
    return sorted({k[i] for k in keys for i in _END_KEYS_AT})


def _asserter(kind: str, *parts: str, exact: bool = False) -> str:
    """`<kind>:` and the joined `parts`. ValueError for an empty part, a control
    character or a result over ASSERTER_CHARS_MAX; with `exact`, also for one ending in
    `:`, `/` or `@`, which `owns` would read as a prefix of other asserters."""
    if not all(parts) or any(_CONTROL.search(p) for p in parts):
        raise ValueError("asserter_invalid")
    out = f"{kind}:{''.join(parts)}"
    if len(out) > ASSERTER_CHARS_MAX or (exact and out.endswith(_PREFIX_ENDS)):
        raise ValueError("asserter_invalid")
    return out


def field_asserter(name: str) -> str:
    """`field:<name>`: a link a declared metadata field states."""
    return _asserter("field", name)


def extractor_asserter(source_key: str, extractor_id: str, version: int) -> str:
    """`extractor:<source key>/<id>@<version>`: a source's reference extractor."""
    return _asserter("extractor", source_key, "/", extractor_id, "@", str(version))


def block_asserter(source_key: str, block_id: str, version: int) -> str:
    """`block:<source key>/<id>@<version>`: a source's machine block."""
    return _asserter("block", source_key, "/", block_id, "@", str(version))


def board_asserter(board_id: str) -> str:
    """`board:<id>`; a closing `/` is kept, which makes the asserter a class of one
    board's rows under `owns`."""
    return _asserter("board", board_id)


def person_asserter(actor: str) -> str:
    """`person:<folded principal>`: an assertion a person made, under any spelling."""
    return _asserter("person", fold_principal(actor), exact=True)


def agent_asserter(actor: str) -> str:
    """`agent:<actor>`: an assertion an agent made."""
    return _asserter("agent", actor, exact=True)


def asserter_kind(asserter: str) -> AsserterKind:
    """Who stands behind an asserter: a source's rule (`field`, `stated`, `extractor`,
    `block`, `board`), a person or an agent. ValueError for an unknown prefix, so a row no
    class owns is never diffed."""
    prefix, sep, _ = asserter.partition(":")
    if sep and prefix in _SOURCE_KINDS:
        return "source"
    if sep and prefix == "person":
        return "person"
    if sep and prefix == "agent":
        return "agent"
    raise ValueError("asserter_invalid")
