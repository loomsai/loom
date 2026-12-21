"""Two purges of what Loom derives from documents.

**By tombstone age** (`purge_page`, the `knowledge_retired_purge` worker): a key whose
newest version is a tombstone older than `tombstone_purge.TOMBSTONE_DAYS` loses every
version up to it. Keys are paged per org in sort-key order from a cursor, without
FINAL: a revived key's old tombstone keeps matching until a merge collapses it, and
`purge_tombstones`' own FINAL check leaves it, so the page moves past it instead of
reading it again. `loom.document_marks` keeps closed episodes (history) and
`loom.document_mark_events` expires by partition TTL: neither is paged here. An ended
document link goes with its reverse rows, which carry its tombstone.

**By privacy removal** (`purge_documents`, the `knowledge_document_purge` worker and the
erasures): every version and copy of a removed document, or every version below a
revision, in every table of `PURGED_TABLES`, the Postgres authority first and
`loom.documents` last, so a retry finds every key and nothing republishes
(docs/architecture/decision-lineage.md, "Purge"). Each delete names literal keys or a
floor read before the first delete, so a repeat is a no-op. A floor never passes what
step 0 read: a whole purge goes up to one past the highest revision it saw, so a version
written while the purge runs numbers above it and stays. An address it saw nothing of
has every version as its floor, lowered to 0 when the Postgres head lock finds it
written since. Of the ingestion jobs and drafts, which a new write at the address
reaches first, it takes only those written before the address's removal. A live head is
never purged, and a live head still carrying a removed `doc_id` is never treated as
written again: it is answered in `PurgeResult.unremoved` for its caller to tombstone.
`residue` counts what a purge leaves, by the same floors.

Under the ClickHouse authority, a `loom authority migrate` pre-copy holds the documents'
heads and dataset catalog too: after its deletes, a purge that named an address takes the
namespace out of it (`authority_copy.forget`), to be copied again, purged, by the next pass,
and so does one that then raised; a stopped pass leaves that to its next walk. `residue`
counts the pre-copy's rows of the addresses below the same floors.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal

from server.core import authority_copy, ch_params, pg
from server.core.ch import sequential_reads
from server.core.key_range import key_range_where
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client
from server.core.tombstone_purge import TOMBSTONE_DAYS, purge_tombstones
from server.core.vectors.index import state as index_state
from server.knowledge.domain.item_links import (
    ALIAS_KEY,
    ALIAS_OWNERS_TABLE,
    ALIAS_TABLE,
    AUDIT_TABLE,
    DERIVATION_TABLE,
    END_AS_LINK,
    END_KEY_IN,
    ENDS_TABLE,
    FACET_ITEMS_TABLE,
    FACET_KEY,
    FACET_TABLE,
    LINK_KEY,
    LINK_TABLE,
    TableKey,
    link_ends,
)
from server.knowledge.domain.legal_holds import HELD_DOCUMENTS_SQL
from server.knowledge.domain.removals import PURGE_ACTOR, record_doc_id
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import blobs, chunks, documents, held_items, pg_documents

log = logging.getLogger(__name__)

_S = "String"
# the enum columns' types, as the tables declare them, so a keyed delete matches
_KIND = "Enum8('derived_from' = 1, 'replaces' = 2, 'rests_on' = 3)"
_CAUSE = "Enum8('code' = 1, 'source' = 2, 'decision' = 3)"
# each table's sort key with its ClickHouse types, org first
DOCUMENT_KEYS: dict[str, tuple[tuple[str, str], ...]] = {
    "loom.document_parses": (("org", _S), ("namespace", _S), ("source_uri", _S)),
    "loom.document_anchors": (
        ("org", _S),
        ("code_namespace", _S),
        ("path", _S),
        ("qualified_name", _S),
        ("namespace", _S),
        ("source_uri", _S),
        ("anchor_key", _S),
    ),
    "loom.document_open_marks": (
        ("org", _S),
        ("namespace", _S),
        ("source_uri", _S),
        ("section_key", _S),
        ("cause", _CAUSE),
    ),
    "loom.document_links": (
        ("org", _S),
        ("namespace", _S),
        ("source_uri", _S),
        ("kind", _KIND),
        ("edge_id", "UUID"),
    ),
    # the reverse rows mirror the edges' versions, tombstones included
    "loom.document_link_targets": (
        ("org", _S),
        ("target_namespace", _S),
        ("target_key", "UInt64"),
        ("kind", _KIND),
        ("namespace", _S),
        ("source_uri", _S),
        ("edge_id", "UUID"),
    ),
}
PAGE_KEYS = 10_000  # not a setting: tombstoned keys one page reads


async def purge_page(
    org: str,
    table: str,
    after: tuple[Any, ...] | None,
    *,
    holds: Mapping[str, Any] | None = None,
    ch: _CHClient | None = None,
) -> tuple[tuple[Any, ...] | None, int]:
    """Purge one page of `org`'s keys of `table` holding a tombstone older than
    TOMBSTONE_DAYS, after `after` (the key below org; None from the start): the next
    page's start (None once a page came back short) and the keys purged. With `holds`,
    the hold parameters of the namespaces with an active legal hold
    (`legal_holds.held_params_of`, read once for the walk), a held document's keys stay;
    a hold target of a kind this build does not know fails the statement."""
    ch = ch or _default_client()
    key = DOCUMENT_KEYS[table]
    names = [c for c, _ in key]
    params: dict[str, Any] = {"days": TOMBSTONE_DAYS, "lim": PAGE_KEYS}
    since = key_range_where(names[1:], org, after, None, params, types=[t for _, t in key[1:]])
    if holds:
        since += f" AND (namespace, source_uri) NOT IN ({HELD_DOCUMENTS_SQL})"
        params |= holds
    rows = await ch.query_all(
        f"SELECT {', '.join(names)} FROM {table}"
        f" WHERE tombstoned_at < now64(3) - INTERVAL {{days:UInt32}} DAY{since}"
        f" ORDER BY {', '.join(names)} LIMIT {{lim:UInt32}}",
        params,
    )
    keys = [tuple(r[c] for c in names) for r in rows]
    purged = await purge_tombstones(ch, table, key, keys)
    # the next start is stored as JSON: an edge id as its text
    after_last = (
        tuple(str(v) if isinstance(v, uuid.UUID) else v for v in keys[-1][1:]) if keys else None
    )
    return (after_last if len(keys) >= PAGE_KEYS else None), purged


# --- The purge of documents removed for privacy ---

# Every table that holds a document's text or a copy derived from it, purged by
# purge_documents in this order (tests/unit/test_document_purge_coverage.py): `pg:` the
# Postgres authority's tables, `copy:` those of a `loom authority migrate` pre-copy, which
# loses the whole namespace under the ClickHouse authority.
PURGED_TABLES: Final = (
    "pg:loom.knowledge_heads",
    "pg:loom.knowledge_deliveries",
    "pg:loom.knowledge_jobs",
    "pg:loom.knowledge_datasets",
    "loom.chunks",
    "loom.chunk_terms",
    "loom.chunk_supersessions",
    "loom.chunk_vectors",
    "loom.document_parses",
    "loom.discussion_turns",
    "loom.knowledge_held_items",
    "loom.document_anchors",
    "loom.dataset_rows",
    "loom.datasets",
    "loom.knowledge_ingestions",
    "loom.document_open_marks",
    "loom.document_marks",
    "loom.document_mark_events",
    "loom.document_links",
    "loom.document_link_targets",
    "loom.document_drafts",
    "loom.decision_proposals",
    "loom.item_link_ends",
    "loom.item_links",
    "loom.address_aliases",
    "loom.address_alias_owners",
    "loom.document_facets",
    "loom.document_facet_items",
    "loom.item_derivations",
    "loom.link_audit_labels",
    "loom.document_blobs",
    "loom.documents",
    "copy:loom.knowledge_heads",
    "copy:loom.knowledge_datasets",
)
# Tables with a source_uri column that purge_documents leaves, and why.
NOT_DOCUMENT_CONTENT: Final = {
    "loom.decision_sources": (
        "lineage of decisions: the cascade deletes or keeps the decisions mined from a"
        " purged document, and purge_decisions scrubs their edges"
    ),
    "loom.document_removals": "the removal's own record: an address and a cause, no text",
    "loom.erasure_hold_waits": (
        "an erasure's wait on a held document: an address and hold numbers, no text; the"
        " release leg marks it done, and a done row is deleted 90 days after it finished"
    ),
}
# The floor of a whole purge: every version. Fits UInt64 and a Postgres bigint.
FULL: Final = pg_documents.WHOLE
MAX_ADDRESSES: Final = 1000  # not a setting: the addresses one call purges
# The widest value a floor array and a removal time array hold, for the slices' field
# rule: a DateTime64 parameter renders its microseconds ('2026-12-01 12:00:00.123456').
_NUM_W: Final = ch_params.rendered_width(FULL)
_TIME_W: Final = len("'2026-12-01 12:00:00.123456', ")
_NS: Final = "org = {org:String} AND namespace = {ns:String}"
_SCOPE: Final = _NS + " AND source_uri IN {uris:Array(String)}"
_WHOLE_SCOPE: Final = _NS + " AND source_uri IN {full:Array(String)}"
_FLOOR: Final = "transform(source_uri, {uris:Array(String)}, {%s:Array(UInt64)}, toUInt64(0))"
# Below each address's floor: its revision; its `loom.documents` version, which the
# chunks, the datasets' rows and Postgres' datasets carry; its parse's version, which the
# anchors carry. An address outside the bound array matches nothing.
_REV_FLOOR: Final = _FLOOR % "revs"
REV: Final = "revision < " + _REV_FLOOR
VER: Final = "doc_version < " + _FLOOR % "vers"
PVER: Final = "version < " + _FLOOR % "pvers"
_SYNC: Final = " SETTINGS lightweight_deletes_sync = 2"
# Tables with no revision column (knowledge_ingestions written before revisions read 0):
# only a whole purge deletes their rows. A purge below a live head's revision keeps the
# live document's ingestions, marks, links and drafts, and every decision proposal that
# quotes the address, one mined from a purged revision too: a proposal stores no
# revision. The tables of RETRACTED_BELOW also lose, below a floor, the keys their owner
# no longer asserts, and `loom.item_derivations`, which holds digests and counts and no
# text, is kept below a head. Each owner-keyed table comes after the table holding its
# rows in another order, as in RETRACTED_BELOW.
WHOLE_ONLY: Final = (
    "loom.knowledge_ingestions",
    "loom.document_open_marks",
    "loom.document_marks",
    "loom.document_mark_events",
    "loom.document_links",
    "loom.document_link_targets",
    "loom.document_drafts",
    "loom.decision_proposals",
    ENDS_TABLE,
    LINK_TABLE,
    ALIAS_TABLE,
    ALIAS_OWNERS_TABLE,
    FACET_TABLE,
    FACET_ITEMS_TABLE,
    DERIVATION_TABLE,
)
# The column naming a WHOLE_ONLY table's owner document where it is not source_uri: a link
# or alias row belongs to the item that asserts it.
_OWNER_COLUMN: Final[Mapping[str, str]] = MappingProxyType(
    dict.fromkeys((ENDS_TABLE, LINK_TABLE, ALIAS_OWNERS_TABLE, ALIAS_TABLE), "owner_uri")
)
# The tables of WHOLE_ONLY a new write at an address reaches before any `loom.documents`
# row (a queued ingestion, a draft of a document not yet published): a whole purge takes
# only their rows written before the address's removal, so a job or a draft written
# since stays.
WRITTEN_FIRST: Final = ("loom.knowledge_ingestions", "loom.document_drafts")
_BEFORE_REMOVAL: Final = (
    " AND created_at < transform(source_uri, {full:Array(String)},"
    " {removed_at:Array(DateTime64(3))}, toDateTime64(0, 3))"
)
# A decision proposal's `namespace` is its decision's; the quoted document's is
# `doc_namespace`, and a proposal of a decision in any namespace may quote it.
_QUOTING_SCOPE: Final = (
    "org = {org:String} AND doc_namespace = {ns:String} AND source_uri IN {full:Array(String)}"
)
# Each table `residue_by_uri` counts below a floor, the floor array it binds, and its
# predicate. `loom.chunk_terms` has no source column: its rows go with their chunks'.
_FLOORED: Final = (
    ("loom.documents", "revs", REV),
    ("loom.chunks", "vers", VER),
    ("loom.chunk_supersessions", "vers", VER),
    ("loom.document_parses", "revs", REV),
    ("loom.discussion_turns", "revs", REV),
    ("loom.knowledge_held_items", "revs", REV),
    ("loom.document_anchors", "pvers", PVER),
    ("loom.dataset_rows", "vers", VER),
    ("loom.datasets", "revs", REV),
)
# Extractor audit samples of a purged address: a sample below the floor names a match in
# text the purge removes. Its owner is (owner_namespace, owner_uri), the namespace its
# source's. A whole address's floor is one past the highest revision step 0 saw (FULL
# when it saw none), so a sample of a revision written since stays.
_AUDIT_BELOW: Final = (
    "org = {org:String} AND owner_namespace = {ns:String} AND owner_uri IN {uris:Array(String)}"
    " AND owner_revision < transform(owner_uri, {uris:Array(String)}, {revs:Array(UInt64)},"
    " toUInt64(0))"
)


@dataclass(frozen=True, slots=True)
class _Owned:
    """A table an item's derivation writes, read by its owner, and the tables holding
    copies of its rows (`partners`, each with its key expression; "" is `key`'s)."""

    table: str
    key: TableKey
    owner: str
    partners: tuple[tuple[str, str], ...]


# Below a floor an owned pair loses every version of each key its owner no longer asserts
# (its newest version is a tombstone, whoever asserted it: an explicit person:, agent: or
# board: key the owner retracted goes too), so the text below the live head leaves no row
# and no read of an earlier time. A live key stays: the live text states it. Each pair is
# read from its owner-keyed table, which is deleted last, after its partners, so a run
# that stopped between two deletes reads the keys again. A link tombstone is therefore no
# durable change event.
RETRACTED_BELOW: Final = (
    _Owned(LINK_TABLE, LINK_KEY, "owner_uri", ((ENDS_TABLE, END_AS_LINK),)),
    _Owned(ALIAS_OWNERS_TABLE, ALIAS_KEY, "owner_uri", ((ALIAS_TABLE, ""),)),
    _Owned(FACET_ITEMS_TABLE, FACET_KEY, "source_uri", ((FACET_TABLE, ""),)),
)
# An address's newest derivation record still owes a derive of what the purge removed:
# it is `pending`, or below the address's floor.
_RECORD_BEHIND: Final = (
    f"SELECT source_uri, 1 AS n FROM {DERIVATION_TABLE} WHERE {_SCOPE} GROUP BY source_uri"
    f" HAVING argMax(state, version) = 'pending' OR argMax(revision, version) < {_REV_FLOOR}"
)
# The tables whose unfinished mutations hold a purge back; `loom.chunk_terms` only until
# the caller sent its own unwaited postings delete.
_MUTATED: Final = (
    "chunks",
    "chunk_supersessions",
    "document_parses",
    "discussion_turns",
    "knowledge_held_items",
    "document_anchors",
    "datasets",
    "dataset_rows",
    "knowledge_ingestions",
    "document_open_marks",
    "document_marks",
    "document_mark_events",
    "document_links",
    "document_link_targets",
    "document_drafts",
    "decision_proposals",
    "item_link_ends",
    "item_links",
    "address_alias_owners",
    "address_aliases",
    "document_facet_items",
    "document_facets",
    "item_derivations",
    "link_audit_labels",
    "documents",
    "document_blobs",
)


@dataclass(slots=True)
class PurgeResult:
    done: list[str]
    left: list[str]
    statements: int
    # Whole purges only: live heads still carrying a removed doc_id. No statement names
    # them; they are in `left` too, for the caller to tombstone and purge again.
    unremoved: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Plan:
    """One slice's floors and the literal keys its deletes name, read before any."""

    uris: list[str] = field(default_factory=list)
    revs: list[int] = field(default_factory=list)
    vers: list[int] = field(default_factory=list)
    pvers: list[int] = field(default_factory=list)
    # The addresses purged whole: every version step 0 read, and the tables with no
    # revision column. Their floor is one past the highest revision step 0 saw; `FULL`
    # only for an address it found no head and no row of.
    whole: list[str] = field(default_factory=list)
    unremoved: list[str] = field(default_factory=list)
    doc_ids: list[str] = field(default_factory=list)
    shas: list[str] = field(default_factory=list)
    reads: int = 0

    def bind(self, org: str, namespace: str, floor: str) -> dict[str, Any]:
        """The scope, the address array and one floor array aligned with it."""
        return {"org": org, "ns": namespace, "uris": self.uris, floor: getattr(self, floor)}

    def whole_flags(self) -> list[bool]:
        whole = set(self.whole)
        return [u in whole for u in self.uris]

    def seen(self) -> dict[str, int]:
        """Each whole address's first revision step 0 did not see: its floor, or 0 for
        an address it found nothing of."""
        floors = dict(zip(self.uris, self.revs, strict=True))
        return {u: 0 if floors[u] == FULL else floors[u] for u in self.whole}

    def keep(self, written: Collection[str]) -> set[str]:
        """Lower to 0 every floor of each address step 0 found nothing of that is in
        `written`, and take it out of `whole`: each row of it is a new write's. Answers
        those addresses."""
        kept = {u for u, f in zip(self.uris, self.revs, strict=True) if f == FULL and u in written}
        for i, uri in enumerate(self.uris):
            if uri in kept:
                self.revs[i] = self.vers[i] = self.pvers[i] = 0
        self.whole = [u for u in self.whole if u not in kept]
        return kept


def _checked(
    uris: Sequence[str],
    below_revision: Mapping[str, int] | None,
    removed_doc_ids: Mapping[str, Collection[str]] | None,
    removed_at: Mapping[str, datetime] | None,
) -> list[str]:
    """The call's addresses, deduplicated in order; ValueError before any statement."""
    wanted = list(dict.fromkeys(uris))
    if len(wanted) > MAX_ADDRESSES:
        raise ValueError(f"a purge takes at most {MAX_ADDRESSES} addresses a call")
    if below_revision is not None:
        # a floor of FULL purges whole, which needs the removal's doc_ids and time
        bad = next((u for u in wanted if below_revision.get(u, FULL) >= FULL), None)
        if bad is not None:
            raise ValueError(f"below_revision names no floor below FULL for {bad!r}")
    elif not ((removed_doc_ids or {}).keys() & (removed_at or {}).keys()).issuperset(wanted):
        raise ValueError("a whole purge names the removed doc_ids and the removal of each address")
    return wanted


def _slices(uris: Sequence[str]) -> Iterator[list[str]]:
    """The addresses in slices whose `uris`, floor and removal time arrays each render
    within one form field, whatever floors step 0 finds."""
    return ch_params.chunks_multi(
        list(uris),
        widths=lambda u: (ch_params.rendered_width(u), _NUM_W, _NUM_W, _NUM_W, _TIME_W),
    )


def _whole_only(
    org: str, namespace: str, full: list[str], removed_at: Mapping[str, datetime]
) -> Iterator[tuple[str, str, str, dict[str, Any]]]:
    """Each table of `WHOLE_ONLY` with the column naming its owner document, its predicate
    over the whole addresses `full` and its parameters: a table of `WRITTEN_FIRST` only
    below each address's removal time, and the decision proposals by the document they
    quote."""
    scope = {"org": org, "ns": namespace, "full": full}
    before = {**scope, "removed_at": [removed_at[u] for u in full]}
    for table in WHOLE_ONLY:
        if table in WRITTEN_FIRST:  # both carry source_uri, which _BEFORE_REMOVAL names
            yield table, "source_uri", _WHOLE_SCOPE + _BEFORE_REMOVAL, before
        elif table == "loom.decision_proposals":
            yield table, "source_uri", _QUOTING_SCOPE, scope
        else:
            col = _OWNER_COLUMN.get(table, "source_uri")
            yield table, col, f"{_NS} AND {col} IN {{full:Array(String)}}", scope


def floor_of(
    head: Mapping[str, Any] | None,
    uri: str,
    below_revision: Mapping[str, int] | None,
    removed_doc_ids: Mapping[str, Collection[str]] | None,
) -> int | None:
    """The address's floor: every version below it goes. None for a live head still
    carrying a removed doc_id, which no statement may name."""
    live = head is not None and head.get("superseded_at") is None
    head_rev = int((head or {}).get("revision") or 0)
    if below_revision is not None:
        floor = int(below_revision[uri])
        return min(floor, head_rev) if live else floor
    if head is None:
        return FULL
    removed = {record_doc_id(str(d)) for d in (removed_doc_ids or {})[uri]}
    if record_doc_id(str(head.get("doc_id") or "")) in removed:
        return None if live else FULL
    # written again since (a write takes a new doc_id), live or deleted again: what is
    # older than its head goes, and a deletion keeps its restore window
    return head_rev


async def _plan(
    org: str,
    namespace: str,
    uris: list[str],
    below_revision: Mapping[str, int] | None,
    removed_doc_ids: Mapping[str, Collection[str]] | None,
    ch: _CHClient,
    *,
    counting: bool = False,
) -> _Plan:
    """Step 0: the heads, each address's floors, and the doc_ids and originals of what
    goes, every version read (no FINAL). A floor stops one past the highest revision read
    (`_bounded`), and the version floors one past the highest version, so a version
    written while the purge runs stays. `counting` (residue) purges an unremoved address
    whole, so it never reads clean."""
    heads = await documents.head_facts(org, namespace, uris, ch=ch)
    plan = _Plan(reads=1)
    for uri in uris:
        floor = floor_of(heads.get(uri), uri, below_revision, removed_doc_ids)
        if floor is None:
            plan.unremoved.append(uri)
            if not counting:
                continue
            floor = FULL
        plan.uris.append(uri)
        plan.revs.append(floor)
        if floor == FULL:
            plan.whole.append(uri)
    if not plan.uris:
        return plan
    f = _FLOOR % "revs"
    n = len(plan.uris)
    # A version step 0 does not read (written since) has a higher revision and version
    # than every one it reads, so each floor without a row at or above it stops one past
    # the highest it read.
    per_uri = {
        str(r["source_uri"]): r
        for r in await ch.query_all(
            "SELECT source_uri, max(revision) AS top,"
            f" ifNull(minIfOrNull(version, revision >= {f}), max(version) + 1) AS vfloor,"
            f" groupUniqArrayIf(blob_path, revision < {f} AND blob_path != '') AS blobs,"
            f" groupUniqArrayIf(artifact_sha256, revision < {f} AND artifact_sha256 != '')"
            " AS artifacts,"
            f" groupUniqArrayIf(toString(doc_id), revision < {f}) AS doc_ids"
            f" FROM loom.documents WHERE {_SCOPE} GROUP BY source_uri LIMIT {{n:UInt32}}",
            {**plan.bind(org, namespace, "revs"), "n": n},
        )
    }
    plan.revs = [
        _bounded(floor, heads.get(uri), per_uri.get(uri))
        for uri, floor in zip(plan.uris, plan.revs, strict=True)
    ]
    parsed = {
        str(r["source_uri"]): int(r["pfloor"])
        for r in await ch.query_all(
            "SELECT source_uri,"
            f" ifNull(minIfOrNull(version, revision >= {f}), max(version) + 1) AS pfloor"
            f" FROM loom.document_parses WHERE {_SCOPE} GROUP BY source_uri LIMIT {{n:UInt32}}",
            {**plan.bind(org, namespace, "revs"), "n": n},
        )
    }
    plan.reads += 2
    plan.vers = [int(per_uri[u]["vfloor"]) if u in per_uri else FULL for u in plan.uris]
    plan.pvers = [parsed.get(u, FULL) for u in plan.uris]
    plan.doc_ids = sorted({str(i) for r in per_uri.values() for i in r["doc_ids"]})
    plan.shas = sorted({str(x) for r in per_uri.values() for x in (*r["blobs"], *r["artifacts"])})
    return plan


def _bounded(floor: int, head: Mapping[str, Any] | None, row: Mapping[str, Any] | None) -> int:
    """`floor`, no higher than one past the highest revision step 0 saw in the head or
    any row: a version written since numbers above both. Unchanged when it saw none (a
    write over no head numbers 1, like the rows a purge may have left)."""
    seen = [int(r) for r in ((row or {}).get("top"), (head or {}).get("revision")) if r is not None]
    return min(floor, max(seen) + 1) if seen else floor


async def purge_documents(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    below_revision: Mapping[str, int] | None = None,
    removed_doc_ids: Mapping[str, Collection[str]] | None = None,
    removed_at: Mapping[str, datetime] | None = None,
    vectors: Literal["now", "window"],
    due_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> PurgeResult:
    """Purge these addresses of one namespace, at most `MAX_ADDRESSES`. With
    `below_revision`, every version below each address's floor, which is below `FULL`
    (lowered to a live head's revision); without, every version and copy of each address,
    which needs, for every address, `removed_doc_ids`, the doc_ids the removal recorded, and
    `removed_at`, when it removed them (naive UTC, as a ClickHouse time reads): an ingestion
    or a draft written since stays. `vectors`: `window` joins the namespace's purge window,
    closed no later than `due_by`; `now` asks for the rebuild at the next audit. Each delete
    names literal keys or a floor read before the first, so a repeat is a no-op. Below a
    floor that keeps the document, a held value's released or purged row is stored again
    at the floor first, without the purged revisions' text: the decision outlives the
    versions it was made on (`held_items.carry_decisions`). An exception propagates; the
    deletes sent before it stand. Under the ClickHouse authority, every call that named an
    address, a retry and one that then raised too, takes the namespace out of a `loom
    authority migrate` pre-copy after its deletes; a stopped pass leaves that to its next
    walk, which purges the batch again."""
    if vectors not in ("now", "window"):
        raise ValueError(f"vectors is 'now' or 'window', not {vectors!r}")
    wanted = _checked(uris, below_revision, removed_doc_ids, removed_at)
    client = ch or _default_client()
    result = PurgeResult(done=[], left=[], statements=0)
    named = False
    try:
        for part in _slices(wanted):
            with sequential_reads():
                plan = await _plan(org, namespace, part, below_revision, removed_doc_ids, client)
            result.statements += plan.reads
            result.unremoved += plan.unremoved
            result.left += plan.unremoved
            if plan.uris:
                named = True
                result.statements += await _purge_slice(
                    org, namespace, plan, removed_at or {}, client, vectors=vectors, due_by=due_by
                )
                result.done += plan.uris
    except Exception:
        # The slice that raised and every slice before it may have sent deletes.
        if named:
            try:
                await _leave_copy(org, namespace, client)
            except Exception as e:  # noqa: BLE001 — the purge's own failure is the one to raise
                log.warning(
                    "document purge: %s/%s stays in the pre-copy until the next walk: %s",
                    log_value(org),
                    log_value(namespace),
                    type(e).__name__,
                )
        raise
    if named:
        await _leave_copy(org, namespace, client)
    return result


async def _leave_copy(org: str, namespace: str, ch: _CHClient) -> None:
    """A `loom authority migrate` pre-copy holds the heads and the dataset catalog too: the
    namespace leaves it, to be copied again, purged, by the next pass. After the deletes: a
    copy in flight holds the org's lock `forget` takes, so one that read a purged row
    commits before it, and a pass defers while a delete of a table it copies applies."""
    if (copy := await authority_copy.marker(ch)) is not None:
        await authority_copy.forget(copy, org, [namespace])


async def _purge_slice(
    org: str,
    namespace: str,
    plan: _Plan,
    removed_at: Mapping[str, datetime],
    ch: _CHClient,
    *,
    vectors: Literal["now", "window"],
    due_by: datetime | None,
) -> int:
    """Steps 1-10 for one slice, in order: the authority first, `loom.documents` last.
    Answers the statements sent."""
    with sequential_reads():
        versions = sorted(
            {
                (str(r["source_uri"]), int(r["doc_version"]))
                for r in await ch.query_all(
                    f"SELECT DISTINCT source_uri, doc_version FROM loom.chunks WHERE {_SCOPE}"
                    f" AND {VER} UNION DISTINCT SELECT DISTINCT source_uri, doc_version"
                    f" FROM loom.chunk_supersessions WHERE {_SCOPE} AND {VER}",
                    plan.bind(org, namespace, "vers"),
                )
            }
        )
        datasets = {
            (str(r["source_uri"]), str(r["dataset_id"]))
            for r in await ch.query_all(
                f"SELECT DISTINCT source_uri, dataset_id FROM loom.datasets WHERE {_SCOPE}"
                f" AND {REV}",
                plan.bind(org, namespace, "revs"),
            )
        }
    sent = 2
    # the whole purge's addresses written since step 0: by the Postgres head lock, then
    # by a read of `loom.documents` before step 8
    since: set[str] = set()
    if pg.enabled():  # 1: the authority first, so nothing republishes what follows
        since = await pg_documents.delete_pg_knowledge_by_uris(
            org,
            namespace,
            plan.uris,
            doc_ids=plan.doc_ids,
            floors=plan.revs,
            floor_versions=plan.vers,
            whole=plan.whole_flags(),
            removed_at=[removed_at.get(u) for u in plan.uris],
        )
        sent += 1
        # an address step 0 found nothing of that the head lock finds written: no
        # delete below names it, so the new write keeps its derived rows
        if kept := plan.keep(since):
            versions = [v for v in versions if v[0] not in kept]
            datasets = {d for d in datasets if d[0] not in kept}
    dataset_ids = sorted({i for _, i in datasets})
    scope = {"org": org, "ns": namespace}
    for part in ch_params.chunks(versions):
        # 2: the chunk rows, then their postings (chunks.delete_versions sends both)
        await chunks.delete_versions(org, namespace, part, ch=ch)
        # 3: after the chunks: a supersession removed first makes its chunks live
        await ch.execute(
            f"DELETE FROM loom.chunk_supersessions WHERE {_NS}"
            f" AND (source_uri, doc_version) IN {{rows:Array(Tuple(String, UInt64))}}{_SYNC}",
            {**scope, "rows": part},
        )
        sent += 6  # chunks; the postings: ids, delete, count, delete; supersessions
    # 4: a vector copy leaves only at a rebuild's partition drop
    if vectors == "window":
        await index_state.request_purge_within(
            DOCUMENT_INDEX, org, namespace, actor=PURGE_ACTOR, due_by=due_by, ch=ch
        )
    else:
        await index_state.request_purge(DOCUMENT_INDEX, org, namespace, actor=PURGE_ACTOR, ch=ch)
    sent += 1
    # 5c first: a released or purged value's row is stored again at its address's floor
    # without its text, so the delete below keeps the person's decision
    whole = set(plan.whole)
    if floors := {u: f for u, f in zip(plan.uris, plan.revs, strict=True) if u not in whole and f}:
        await held_items.carry_decisions(org, namespace, floors, ch=ch)
        sent += 1
    # 5: section paths hold transcript words; 5b: speakers and participants; 5c: held
    # values, sealed, and their previews; 6: anchors
    for table, floor, below in (
        ("loom.document_parses", "revs", REV),
        ("loom.discussion_turns", "revs", REV),
        ("loom.knowledge_held_items", "revs", REV),
        ("loom.document_anchors", "pvers", PVER),
    ):
        await ch.execute(
            f"DELETE FROM {table} WHERE {_SCOPE} AND {below}{_SYNC}",
            plan.bind(org, namespace, floor),
        )
        sent += 1
    # 7: cell values are content; a dataset keeps its id across versions
    for ids in ch_params.chunks(dataset_ids):
        await ch.execute(
            f"DELETE FROM loom.dataset_rows WHERE {_SCOPE}"
            f" AND dataset_id IN {{ids:Array(String)}} AND {VER}{_SYNC}",
            {**plan.bind(org, namespace, "vers"), "ids": ids},
        )
        sent += 1
    await ch.execute(
        f"DELETE FROM loom.datasets WHERE {_SCOPE} AND {REV}{_SYNC}",
        plan.bind(org, namespace, "revs"),
    )
    sent += 1
    # 8, 8b: no revision column, so whole purges only, none of an address written since
    # step 0, and no ingestion or draft written since the removal; a mark written after
    # this step is counted by `residue` and goes at the next pass
    since |= await _written_since(org, namespace, plan, ch)
    sent += 1 if plan.whole else 0
    if full := [u for u in plan.whole if u not in since]:
        for table, _, where, params in _whole_only(org, namespace, full, removed_at):
            await ch.execute(f"DELETE FROM {table} WHERE {where}{_SYNC}", params)
            sent += 1
    # 8c: below a floor, the links, aliases and facet values the owner no longer asserts
    if floors:
        sent += await _purge_retracted(org, namespace, floors, ch)
    sent += await _delete_originals(org, namespace, plan.shas, ch)  # 9: documents name them
    # 10: last, so a retry before it still finds every key; an address step 0 found
    # nothing of and that was written since keeps its new rows and audit samples
    revs = [0 if f == FULL and u in since else f for u, f in zip(plan.uris, plan.revs, strict=True)]
    bound = {**plan.bind(org, namespace, "revs"), "revs": revs}
    await ch.execute(f"DELETE FROM {AUDIT_TABLE} WHERE {_AUDIT_BELOW}{_SYNC}", bound)
    await ch.execute(f"DELETE FROM loom.documents WHERE {_SCOPE} AND {REV}{_SYNC}", bound)
    return sent + 2


def _retracted_sql(owned: _Owned) -> str:
    """The keys of `owned`'s table whose newest version is a tombstone, with their owner
    and that version (`top`), for the owners `uris`: a read of the table's owner key
    prefix."""
    return (
        f"SELECT {owned.owner} AS owner, {owned.key.sql} AS k, max(version) AS top"
        f" FROM {owned.table} WHERE {_NS} AND {owned.owner} IN {{uris:Array(String)}}"
        " GROUP BY owner, k HAVING argMax(removed, version) = 1"
    )


async def _purge_retracted(
    org: str, namespace: str, floors: Mapping[str, int], ch: _CHClient
) -> int:
    """For the addresses below a floor, every version of each key whose newest version
    is a tombstone, from each partner and then from the owner-keyed table, each key bound
    by the newest version the read saw of it: a key asserted again after the read keeps
    its new row. Nothing is sent for a pair with no such key. The statements sent."""
    bound = {"org": org, "ns": namespace, "uris": list(floors)}
    sent = 0
    for owned in RETRACTED_BELOW:
        with sequential_reads():
            rows = await ch.query_all(_retracted_sql(owned), bound)
        sent += 1
        pairs = [(owned.key.typed(r["k"]), int(r["top"])) for r in rows]
        keys = f"{{keys:{owned.key.array_type}}}"
        for part in ch_params.chunks_multi(pairs, widths=ch_params.pair_widths):
            cut = [k for k, _ in part]
            keyed = {**bound, "keys": cut, "tops": [t for _, t in part]}
            for table, expr in (*owned.partners, (owned.table, "")):
                expr = expr or owned.key.sql
                where = f"{_NS} AND {owned.owner} IN {{uris:Array(String)}} AND {expr} IN {keys}"
                params = keyed
                if table == ENDS_TABLE:  # ordered by end_key: the links' own keys prune it
                    where += f" AND {END_KEY_IN}"
                    params = {**keyed, "ends": link_ends(cut)}
                await ch.execute(
                    f"DELETE FROM {table} WHERE {where}"
                    f" AND version <= {{tops:Array(UInt64)}}[indexOf({keys}, {expr})]{_SYNC}",
                    params,
                )
                sent += 1
    return sent


async def _written_since(org: str, namespace: str, plan: _Plan, ch: _CHClient) -> set[str]:
    """The whole purge's addresses with a `loom.documents` row step 0 did not see: one at
    or above its floor, or any for an address step 0 found nothing of. Read with
    sequential consistency, just before the deletes it guards."""
    if not plan.whole:
        return set()
    seen = plan.seen()
    with sequential_reads():
        rows = await ch.query_all(
            f"SELECT DISTINCT source_uri FROM loom.documents WHERE {_WHOLE_SCOPE} AND revision"
            " >= transform(source_uri, {full:Array(String)}, {seen:Array(UInt64)}, toUInt64(0))",
            {"org": org, "ns": namespace, "full": list(seen), "seen": list(seen.values())},
        )
    return {str(r["source_uri"]) for r in rows}


async def _delete_originals(org: str, namespace: str, shas: list[str], ch: _CHClient) -> int:
    """The originals and extraction artifacts of the purged versions that no live
    document names nor an open upload or ingestion holds (`blobs.needed`). A bucket that
    refuses the objects' delete raises, so the slice is not answered done."""
    sent = 0
    for part in ch_params.chunks(shas):
        unnamed = sorted(set(part) - await blobs.needed(org, namespace, part, ch=ch))
        sent += 1
        if unnamed:
            deleted = await blobs.delete(org, namespace, unnamed, ch=ch)
            sent += 1
            if deleted.error is not None:
                raise deleted.error
    return sent


async def residue_by_uri(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    below_revision: Mapping[str, int] | None = None,
    removed_doc_ids: Mapping[str, Collection[str]] | None = None,
    removed_at: Mapping[str, datetime] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, int]]:
    """Per address, the rows still below its floor, the floors resolved as
    `purge_documents` resolves them: every row of a whole purge, what is older than a head
    written again, every row of an unremoved address (it never reads clean). The tables
    with no revision column count for whole purges only, an ingestion or a draft only
    when written before the removal. Read with sequential consistency; under the Postgres
    authority its heads, deliveries and jobs count too, and under the ClickHouse authority a
    `loom authority migrate` pre-copy's rows of the addresses. The vector copies leave at a
    rebuild and are not counted. An address with nothing left is absent."""
    wanted = _checked(uris, below_revision, removed_doc_ids, removed_at)
    client = ch or _default_client()
    times = removed_at or {}
    copy = await authority_copy.marker(client) if wanted else None
    out: dict[str, dict[str, int]] = defaultdict(dict)
    for part in _slices(wanted):
        with sequential_reads():
            plan = await _plan(
                org, namespace, part, below_revision, removed_doc_ids, client, counting=True
            )
            if not plan.uris:
                continue
            counted: list[tuple[str, str, str, dict[str, Any]]] = [
                (table, "source_uri", f"{_SCOPE} AND {below}", plan.bind(org, namespace, floor))
                for table, floor, below in _FLOORED
            ]
            counted.append(
                (AUDIT_TABLE, "owner_uri", _AUDIT_BELOW, plan.bind(org, namespace, "revs"))
            )
            if plan.whole:
                counted += _whole_only(org, namespace, plan.whole, times)
            for table, column, where, params in counted:
                uri = "source_uri" if column == "source_uri" else f"{column} AS source_uri"
                for r in await client.query_all(
                    f"SELECT {uri}, count() AS n FROM {table} WHERE {where} GROUP BY source_uri",
                    params,
                ):
                    out[str(r["source_uri"])][table] = int(r["n"])
            for uri, table, n in await _retracted_residue(org, namespace, plan, client):
                out[uri][table] = n
        if pg.enabled():
            for uri, table, n in await pg_documents.purge_residue(
                org,
                namespace,
                plan.uris,
                plan.revs,
                plan.whole_flags(),
                [times.get(u) for u in plan.uris],
            ):
                out[uri][table] = n
        elif copy is not None:
            for uri, table, n in await authority_copy.address_residue(
                copy, org, namespace, plan.uris, plan.revs, plan.vers
            ):
                out[uri][table] = n
    return {uri: tables for uri, tables in out.items() if any(tables.values())}


async def _retracted_residue(
    org: str, namespace: str, plan: _Plan, ch: _CHClient
) -> list[tuple[str, str, int]]:
    """For the addresses below a floor: per owner-keyed table of RETRACTED_BELOW, the keys
    whose newest version is a tombstone (a partner row outlives its key only while the
    owner-keyed row does, since it is deleted first); and 1 in `loom.item_derivations` for
    an address whose newest record is `pending` or below the floor, whose derive has not
    yet retracted what the purged text stated. A derive of a new revision writes a
    `current` record, so a derived head counts 0."""
    whole = set(plan.whole)
    below = {u: f for u, f in zip(plan.uris, plan.revs, strict=True) if u not in whole and f}
    if not below:
        return []
    bound = {"org": org, "ns": namespace, "uris": list(below), "revs": list(below.values())}
    out: list[tuple[str, str, int]] = []
    for owned in RETRACTED_BELOW:
        rows = await ch.query_all(
            f"SELECT owner AS source_uri, count() AS n FROM ({_retracted_sql(owned)})"
            " GROUP BY source_uri",
            bound,
        )
        out += [(str(r["source_uri"]), owned.table, int(r["n"])) for r in rows]
    rows = await ch.query_all(_RECORD_BEHIND, bound)
    return out + [(str(r["source_uri"]), DERIVATION_TABLE, int(r["n"])) for r in rows]


async def residue(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    below_revision: Mapping[str, int] | None = None,
    removed_doc_ids: Mapping[str, Collection[str]] | None = None,
    removed_at: Mapping[str, datetime] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The rows `residue_by_uri` counts, per table over every address."""
    totals: dict[str, int] = defaultdict(int)
    by_uri = await residue_by_uri(
        org,
        namespace,
        uris,
        below_revision=below_revision,
        removed_doc_ids=removed_doc_ids,
        removed_at=removed_at,
        ch=ch,
    )
    for tables in by_uri.values():
        for table, n in tables.items():
            totals[table] += n
    return dict(totals)


async def unfinished_mutations(*, postings: bool = True, ch: _CHClient | None = None) -> int:
    """Unfinished mutations of the tables a purge deletes from: another writer's, or one
    a replica has yet to apply. `postings` False leaves `loom.chunk_terms` out, once the
    caller sent its own unwaited postings delete."""
    tables = [*_MUTATED, "chunk_terms"] if postings else list(_MUTATED)
    row = await (ch or _default_client()).query_one(
        "SELECT count() AS n FROM system.mutations WHERE database = currentDatabase()"
        " AND is_done = 0"
        " AND table IN {tables:Array(String)}",
        {"tables": tables},
    )
    return int((row or {}).get("n") or 0)
