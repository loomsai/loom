"""Legal holds as values: the hold label, the targets, the set of held documents of one
namespace, and the SQL fragments that select held documents inside ClickHouse.

A hold is one row of `loom.legal_holds` per (org, namespace, hold_no), a new version per
change. A document is held when an active hold of its namespace names one of the
`source:<name>` tags of its head (the newest row of its address, live or a tombstone in
its restore window), its address, or the repository whose document set holds it (by its
`repo-doc:<id>:` address). A namespace's mirror holds no holds of its own: the source
targets of its namespace's holds keep the mirror's copies. docs/architecture/legal-holds.md
has the design.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final

from server.code.domain.index.remote import repo_id_of, written_ref
from server.code.domain.index.repo_documents import ADDRESS_ROOT, address_prefix, rid_of
from server.core.errors import ValidationError
from server.core.listed_names import quoted_name
from server.core.naming import is_mirror_name
from server.knowledge.domain.sources import normalize_name, source_tag
from server.memory.domain import trust

# The number of the migration that creates loom.legal_holds;
# tests/unit/test_legal_holds_migration.py ties it to the file.
LEGAL_HOLDS_MIGRATION = 244
# The number of the statement-free migration past which every build projects a
# namespace's holds onto its mirror and reads `repository` targets: a hold on a mirrored
# source or a repository is written only once the fleet runs it.
HOLD_TARGETS_MIGRATION = 273
MAX_ACTIVE_HOLDS = 200  # not a setting: wire contract
MAX_TARGETS = 500  # not a setting: wire contract
MAX_REASON = 500  # not a setting: wire contract
TARGET_KINDS = ("source", "document", "repository")
_KINDS_SQL = "(" + ", ".join(f"'{k}'" for k in TARGET_KINDS) + ")"
HOLD_STATES = ("active", "released")
LEASE_TTL_S = 30  # not a setting: one write's bound
_LABEL = re.compile(r"^[Hh]-([1-9][0-9]{0,8})$")


def hold_label(hold_no: int) -> str:
    """The id a hold is shown and addressed by: 7 -> "H-7"."""
    return f"H-{hold_no}"


def parse_hold_label(label: str) -> int:
    """ "H-7" or "h-7" -> 7; ValueError for anything else."""
    m = _LABEL.match(label.strip())
    if m is None:
        raise ValueError(
            "a legal hold id is H-<number>, where the number is at least 1, has no leading "
            "zero and has at most nine digits"
        )
    return int(m.group(1))


def lease_name(org: str, namespace: str) -> str:
    """The lease every write of a namespace's holds runs under."""
    return f"legal_holds:{org}:{namespace}"


_NOT_MOVED = "Loom couldn't check legal holds, so nothing was moved. Try again in a minute."
# HoldsUnreadableError's message by what the call would have done: `move_over` is a move
# whose copy replaces a deleted document.
UNREADABLE: Final[Mapping[str, str]] = MappingProxyType(
    {
        "delete": "Loom couldn't check legal holds, so nothing was deleted. Try again in a minute.",
        "move": _NOT_MOVED,
        "move_over": _NOT_MOVED,
        "retag": "Loom couldn't check legal holds, so nothing was written. Try again in a minute.",
        "remove": "Loom couldn't check legal holds, so nothing was removed. Try again in a minute.",
        "erase": (
            "Loom couldn't check legal holds, so the erasure was not started. "
            "Try again in a minute."
        ),
        "holds": "Loom couldn't read this namespace's legal holds. Try again in a minute.",
    }
)


def unreadable_message(verb: str) -> str:
    """The message of a refusal for unread holds, by what the call would have done:
    KeyError for a verb no caller words."""
    return UNREADABLE[verb]


class HoldsUnreadable(Exception):
    """The namespace's holds could not be read: every document of it is held until a read
    succeeds."""


@dataclass(frozen=True, slots=True)
class Target:
    kind: str  # source | document | repository
    # the source's name (normalized) | the document's address | the repository's 10-hex id
    value: str
    source_id: str = ""  # the source's id at placement; '' for a document or a repository

    def key(self) -> str:
        return f"{self.kind}:{self.value}"


@dataclass(frozen=True, slots=True)
class Hold:
    org: str
    namespace: str
    hold_no: int
    state: str
    reason: str
    targets: tuple[Target, ...]
    placed_by: str
    placed_at: datetime
    updated_by: str
    updated_at: datetime
    released_by: str
    released_at: datetime | None
    # Its namespace was erased while it was active: its release writes it scrubbed.
    erased_at: datetime | None
    version: int

    @property
    def label(self) -> str:
        return hold_label(self.hold_no)


def _target_of(raw: Any) -> Target:
    kind, value, source_id = (
        (raw["kind"], raw["value"], raw["source_id"]) if isinstance(raw, Mapping) else raw
    )
    if kind not in TARGET_KINDS:
        raise HoldsUnreadable(f"legal hold target of an unknown kind {kind!r}")
    return Target(str(kind), str(value), str(source_id))


def hold_from_row(row: Mapping[str, Any]) -> Hold:
    """The hold a stored row holds. HoldsUnreadable for a state or a target kind this
    build does not know: never read as "no hold"."""
    state = str(row["state"])
    if state not in HOLD_STATES:
        raise HoldsUnreadable(f"legal hold in an unknown state {state!r}")
    return Hold(
        org=str(row["org"]),
        namespace=str(row["namespace"]),
        hold_no=int(row["hold_no"]),
        state=state,
        reason=str(row["reason"]),
        targets=tuple(_target_of(t) for t in row["targets"]),
        placed_by=str(row["placed_by"]),
        placed_at=row["placed_at"],
        updated_by=str(row["updated_by"]),
        updated_at=row["updated_at"],
        released_by=str(row["released_by"]),
        released_at=row["released_at"],
        erased_at=row["erased_at"],
        version=int(row["version"]),
    )


def source_names_of(doc_tags: Iterable[str]) -> frozenset[str]:
    """Every source a document's head names by a `source:<name>` tag: what coverage
    tests."""
    return frozenset(t.removeprefix("source:") for t in doc_tags if t.startswith("source:"))


def source_name_of(doc_tags: Sequence[str]) -> str | None:
    """The first source a document's head names: attribution only, never coverage."""
    return next((t.removeprefix("source:") for t in doc_tags if t.startswith("source:")), None)


def placer_name(actor: str) -> str:
    """How a message names a person: "human:ana@acme.com" -> "ana@acme.com". The wire
    fields keep the actor as stored."""
    return actor.removeprefix(trust.HUMAN_PREFIX).removeprefix(trust.PROCESS_PREFIX)


def would_run_sha256(
    label: str,
    removed_keys: Sequence[str],
    *,
    groups: Iterable[tuple[str, str, str, int, int]],
    counts: Mapping[str, int],
    erasures: Iterable[tuple[str, int, int]],
    still_held: Iterable[tuple[str, int]],
    truncated: bool,
) -> str:
    """The hash a confirming update or release sends: over the hold, the targets it lets
    go, and exact aggregates of what that lets run (each kept group's count and XOR of
    record hashes, each waiting erasure's count and XOR), never an address list, so it
    covers every record whatever their number."""
    body = {
        "deferred_deletions": dict(counts),
        "groups": sorted([list(g) for g in groups]),
        "erasures": sorted([list(e) for e in erasures]),
        "still_held": sorted([list(s) for s in still_held]),
        "truncated": truncated,
    }
    digest = hashlib.sha256(b"loom-hold-release:v1\n")
    digest.update(label.encode() + b"\n")
    digest.update(",".join(sorted(removed_keys)).encode() + b"\n")
    digest.update(json.dumps(body, sort_keys=True, separators=(",", ":")).encode() + b"\n")
    return digest.hexdigest()


def repository_record_name(rid: str) -> str:
    """The `source_name` of a deferral record the repository document leg writes: its
    `repo:<id>` tag, which names the repository in hold reads and never a source."""
    return f"repo:{rid}"


@dataclass(frozen=True, slots=True)
class HeldSet:
    """The active holds of one namespace, as the targets they name."""

    sources: Mapping[str, tuple[int, ...]]  # source name -> hold numbers, sorted
    docs: Mapping[str, tuple[int, ...]]  # address -> hold numbers, sorted
    repos: Mapping[str, tuple[int, ...]] = field(default_factory=dict)  # repo id -> holds

    def covers(
        self, source_names: str | Collection[str] | None, source_uri: str
    ) -> tuple[int, ...]:
        """The numbers of the holds that cover a document: by one source name (a caller
        that knows only the deleting source), every source name of its head, or none,
        by its address, and by the repository its address names (`repo-doc:<id>:<path>`).
        A repository goes by the address alone: a source's document that only links it
        carries its `repo:<id>` tag too, and no repository target holds it."""
        names = (source_names,) if isinstance(source_names, str) else (source_names or ())
        found = {n for name in names for n in self.sources.get(name, ())}
        by_repo = self.repos.get(rid_of(source_uri), ()) if self.repos else ()
        return tuple(sorted({*found, *self.docs.get(source_uri, ()), *by_repo}))

    def has_sources(self) -> bool:
        return bool(self.sources)

    def empty(self) -> bool:
        return not self.sources and not self.docs and not self.repos

    def source_tags(self) -> list[str]:
        return sorted(source_tag(n) for n in self.sources)

    def repo_prefixes(self) -> list[str]:
        """The address prefix of each held repository's document set."""
        return sorted(address_prefix(r) for r in self.repos)


EMPTY = HeldSet({}, {})


def held_set_of(holds: Iterable[Hold], *, documents: bool = True) -> HeldSet:
    """The held set of active holds; ValueError for a released one, which holds nothing.
    `documents` False, for a mirror read through its namespace's holds, keeps the source
    targets alone: a document or repository target names an address of the namespace,
    and the same address in the mirror is another copy."""
    by_kind: dict[str, dict[str, set[int]]] = {k: {} for k in TARGET_KINDS}
    for h in holds:
        if h.state != "active":
            raise ValueError(f"{h.label} is {h.state}, not active")
        for t in h.targets:
            if documents or t.kind == "source":
                by_kind[t.kind].setdefault(t.value, set()).add(h.hold_no)

    def numbers(kind: str) -> dict[str, tuple[int, ...]]:
        return {k: tuple(sorted(v)) for k, v in by_kind[kind].items()}

    return HeldSet(numbers("source"), numbers("document"), numbers("repository"))


def held_set_in(namespace: str, holds: Iterable[Hold]) -> HeldSet:
    """What `holds` cover in `namespace`: in a mirror, which holds none of its own and is
    read through its namespace's holds, their source targets alone."""
    return held_set_of(holds, documents=not is_mirror_name(namespace))


def _repository_id(value: str) -> str:
    """The 10-hex id a repository target's value names: `repo:<id>`, `<id>` or a git
    remote. ValidationError for anything else, which names the value as `written_ref`
    reads it, as a quoted name (`quoted_name`): no reference reader bounds a target's
    value at the wire. It names no value where `written_ref` answers ''."""
    rid = repo_id_of(value)
    if not rid:
        named = written_ref(value)
        raise ValidationError(
            f"target repository: {quoted_name(named) if named else 'the value sent'} "
            "names no repository; name one by its remote (host/owner/name) or its repo:<id> tag"
        )
    return rid


def normalized_targets(raw: Sequence[tuple[str, str]]) -> tuple[Target, ...]:
    """Each (kind, value) once, in the order given: a source's name normalized, an
    address stripped, a repository taken as its id. ValidationError for the first entry
    of an unknown kind, with no value, or naming no repository."""
    out: dict[tuple[str, str], Target] = {}
    for kind, value in raw:
        if kind not in TARGET_KINDS:
            raise ValidationError(f"target {kind}:{value}: kind is source, document or repository")
        if kind == "source":
            value = normalize_name(value)
        elif kind == "repository":
            value = _repository_id(value) if value.strip() else ""
        else:
            value = value.strip()
        if not value:
            raise ValidationError(f"target of kind {kind} names nothing")
        out.setdefault((kind, value), Target(kind, value))
    return tuple(out.values())


def target_key(t: Target) -> str:
    """The sha256 hex of `kind:value`: how a statement names a target let go."""
    return hashlib.sha256(t.key().encode()).hexdigest()


# The repository id of a `repo-doc:<id>:<path>` address, as `rid_of` reads it.
REPO_ID_SQL = "splitByChar(':', source_uri)[2]"

# SQL fragments (SELECTs only, never in a mutation). Every statement binds the parameters
# `held_params` builds; `where` is fixed SQL over `state`, `hold_no`, `t.kind` and `t.value`
# chosen from the constants below, its parameters bound.
ACTIVE = "state = 'active'"


def held_params(org: str, held_ns: Iterable[str], *, owners: Mapping[str, str]) -> dict[str, Any]:
    """`{org:String}`, `{held_ns:Array(String)}` and `{held_mirrors:Array(Tuple(String,
    String))}`: the (mirror, namespace) pair of each mirror of `held_ns` that `owners`
    (mirror -> namespace, from the mirror registry) names. A mirror holds no holds of its
    own; its namespace's source targets keep its copies, so a mirror `owners` leaves out
    reads no hold: `owners` is `{}` only where `held_ns` holds no mirror."""
    names = list(held_ns)
    return {
        "org": org,
        "held_ns": names,
        "held_mirrors": sorted({(m, owners[m]) for m in names if m in owners}),
    }


# A target of a kind this build does not know fails the statement: unread is held.
_KNOWN_KIND = f"throwIf(t.kind NOT IN {_KINDS_SQL}, 'legal hold target of an unknown kind') = 0"
# The (mirror, namespace) pairs `held_params` binds.
_MIRRORS = "{held_mirrors:Array(Tuple(String, String))}"


def held_targets_sql(where: str = ACTIVE) -> str:
    """(namespace, hold_no, kind, value) of the holds `where` selects, and for each mirror
    of `held_mirrors` the source targets of its namespace's holds under the mirror's name.
    The registry names a mirror's namespace (under the Postgres authority, in Postgres),
    so the caller binds the pairs; a mirror written `deleted` keeps its pair, since its
    copies may wait for an erasure."""
    return f"""
SELECT namespace, hold_no, t.kind AS kind, t.value AS value
FROM loom.legal_holds FINAL ARRAY JOIN targets AS t
WHERE org = {{org:String}} AND namespace IN {{held_ns:Array(String)}} AND ({where})
  AND {_KNOWN_KIND}
UNION ALL
SELECT m.mirror AS namespace, h.hold_no AS hold_no, h.kind AS kind, h.value AS value
FROM (
    SELECT namespace, hold_no, t.kind AS kind, t.value AS value
    FROM loom.legal_holds FINAL ARRAY JOIN targets AS t
    WHERE org = {{org:String}} AND ({where})
      AND has(arrayMap(p -> p.2, {_MIRRORS}), namespace)
      AND {_KNOWN_KIND} AND t.kind = 'source'
) AS h
INNER JOIN (
    SELECT p.1 AS mirror, p.2 AS owner FROM (SELECT arrayJoin({_MIRRORS}) AS p)
) AS m ON m.owner = h.namespace
"""


def held_documents_sql(where: str = ACTIVE) -> str:
    """(namespace, source_uri) the holds `where` selects cover: any `source:` tag of the
    head (FINAL), the address, or a repository's document address. `hasAny` on the base
    tags column lets `tags_bloom` drop granules before the ARRAY JOIN."""
    targets = held_targets_sql(where)
    tag = "concat('source:', value)"
    return f"""
SELECT namespace, source_uri FROM loom.documents FINAL
  ARRAY JOIN arrayFilter(x -> startsWith(x, 'source:'), tags) AS stag
WHERE org = {{org:String}} AND namespace IN {{held_ns:Array(String)}}
  AND hasAny(tags, (SELECT groupArray({tag}) FROM ({targets}) WHERE kind = 'source'))
  AND (namespace, stag) IN (SELECT namespace, {tag} FROM ({targets}) WHERE kind = 'source')
UNION DISTINCT
SELECT namespace, source_uri FROM loom.documents
WHERE org = {{org:String}} AND namespace IN {{held_ns:Array(String)}}
  AND (namespace, source_uri) IN (SELECT namespace, value FROM ({targets}) WHERE kind = 'document')
UNION DISTINCT
SELECT namespace, source_uri FROM loom.documents
WHERE org = {{org:String}} AND namespace IN {{held_ns:Array(String)}}
  AND startsWith(source_uri, '{ADDRESS_ROOT}')
  AND (namespace, {REPO_ID_SQL})
      IN (SELECT namespace, value FROM ({targets}) WHERE kind = 'repository')
"""


def covered_sql(where: str = ACTIVE) -> str:
    """A condition over a table of (namespace, source_uri, source_name) records: covered by
    address or head tags, or the recorded source is a source target."""
    return (
        f"((namespace, source_uri) IN ({held_documents_sql(where)}) OR "
        f"(namespace, source_name) IN (SELECT namespace, value FROM ({held_targets_sql(where)}) "
        "WHERE kind = 'source'))"
    )


HELD_TARGETS_SQL = held_targets_sql()
HELD_DOCUMENTS_SQL = held_documents_sql()
# A release or target removal: {h:UInt32} the hold, {gone:Array(String)} the target_key of
# each target let go (500 x 64 characters fit one parameter).
LET_GO = (
    "state = 'active' AND hold_no = {h:UInt32} "
    "AND lower(hex(SHA256(concat(t.kind, ':', t.value)))) IN {gone:Array(String)}"
)
AFTER = f"state = 'active' AND NOT ({LET_GO.removeprefix(ACTIVE + ' AND ')})"
ONE_HOLD = "hold_no = {h:UInt32}"  # one hold in any state (knowledge.legal_hold.get)
# What the hold keeps once the targets of `gone` are let go, and every other active hold.
KEPT_BY_HOLD = (
    "state = 'active' AND hold_no = {h:UInt32} "
    "AND lower(hex(SHA256(concat(t.kind, ':', t.value)))) NOT IN {gone:Array(String)}"
)
OTHER_HOLDS = "state = 'active' AND hold_no != {h:UInt32}"


def released_sql() -> str:
    """(namespace, source_uri) the removed targets cover and no target left on the same
    hold covers: what a release or a target removal stops the hold preserving."""
    return (
        f"SELECT namespace, source_uri FROM ({held_documents_sql(LET_GO)}) "
        f"WHERE (namespace, source_uri) NOT IN ({held_documents_sql(KEPT_BY_HOLD)})"
    )
