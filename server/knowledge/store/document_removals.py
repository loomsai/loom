"""Every statement on `loom.document_removals`, the removal records of documents
(docs/architecture/decision-lineage.md, "Purge").

Each read is `FINAL` under the `(org, namespace)` prefix, except the purge worker's and
the hold release's org-wide walks, carries a `LIMIT` and binds every value. A list of
address hashes or of record keys is bound a slice at a time, each within one form field
(`ch_params`): a hash renders 68 bytes, so a thousand of them never go whole. A record is
rewritten by a new version of its key carrying every stored column; finished records go
by key, every version, once 120 days old (no TTL: a TTL merge could leave an older
version of a key the `FINAL` winner)."""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from server.core import ch_params
from server.core.ch import own_write_reads
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import utc_now
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.legal_holds import covered_sql
from server.knowledge.domain.removals import MECHANISM_OF_CAUSE, STATES, Removal, record_doc_id

TABLE: Final = "loom.document_removals"
_NS: Final = "org = {org:String} AND namespace = {ns:String}"
_KEYS: Final = "(address_sha256, removal_id) IN {keys:Array(Tuple(FixedString(64), String))}"
# The columns a read decodes into a Removal.
_COLUMNS: Final = (
    "removal_id, kind, cause, state, source_name, item_type, item_time, hold_ids, pass_id,"
    " source_uri, toString(address_sha256) AS address_sha256, change_id, rule_id,"
    " toString(doc_id) AS doc_id, changed_at, mechanism, listing_count, listing_digest,"
    " profile_digest"
)
# Every column a rewrite carries, in DDL order; `version` is the rewrite's own.
_STORED: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "address_sha256",
    "removal_id",
    "source_uri",
    "doc_id",
    "kind",
    "cause",
    "state",
    "source_name",
    "item_type",
    "item_time",
    "hold_ids",
    "change_id",
    "rule_id",
    "pass_id",
    "deletes_at",
    "actor",
    "created_at",
    "changed_at",
    "mechanism",
    "listing_count",
    "listing_digest",
    "profile_digest",
)
WHERE_MAX: Final = 10_000  # not a setting: the longest page removals_where answers
REMOVED_PER_ADDRESS: Final = 16  # not a setting: removed records of each kind one address answers
DEFERRED_URIS_MAX: Final = 1_000_000  # not a setting: a source's held addresses
DEFERRED_NAMESPACES_MAX: Final = 10_000  # not a setting: namespaces one release pass reads
# not a setting: past the 89-day document restore window
FINISHED_KEPT: Final = timedelta(days=120)
FINISHED_PAGE: Final = 10_000  # not a setting: finished keys one selection answers
# not a setting: the delete runs about daily, not every pass: only for a page this full,
# or one holding a key this long past FINISHED_KEPT (127 days after changed_at)
FINISHED_MIN_KEYS: Final = 1_000
FINISHED_OVERDUE: Final = timedelta(days=7)
DELETE_KEYS: Final = 1_000  # not a setting: keys one delete names, before the field cut
# Finished records: a purge done, a candidate cancelled, a restorable deferral released or
# retirement settled, and a retirement's candidate a crash left unsettled, which nothing
# finishes once its pass is over.
_FINISHED: Final = (
    "(state IN ('purged', 'cancelled')"
    " OR (kind = 'restorable' AND state IN ('candidate', 'removed')))"
)
# The optional predicates of removals_where, fixed text: a value is only ever bound.
_WHERE_FILTERS: Final = {
    "kind": "kind = {kind:String}",
    "cause": "cause = {cause:String}",
    "change_id": "change_id = {change:String}",
    "source_name": "source_name = {name:String}",
}
_WHERE_PARAMS: Final = {
    "kind": "kind",
    "cause": "cause",
    "change_id": "change",
    "source_name": "name",
}

Key = tuple[str, str]  # (address_sha256, removal_id)


def removal(row: Mapping[str, Any]) -> Removal:
    """A read row as a Removal; the zero `doc_id` reads ''."""
    return Removal(
        removal_id=str(row["removal_id"]),
        kind=str(row["kind"]),
        cause=str(row["cause"]),
        state=str(row["state"]),
        source_name=str(row["source_name"]),
        item_type=str(row["item_type"]),
        item_time=row.get("item_time"),
        hold_ids=tuple(int(h) for h in row.get("hold_ids") or ()),
        pass_id=str(row["pass_id"]),
        source_uri=str(row["source_uri"]),
        address_sha256=str(row["address_sha256"]),
        change_id=str(row["change_id"]),
        rule_id=str(row["rule_id"]),
        doc_id=record_doc_id(str(row["doc_id"])),
        changed_at=row.get("changed_at"),
        mechanism=str(row["mechanism"]),
        listing_count=int(row["listing_count"]),
        listing_digest=str(row["listing_digest"]),
        profile_digest=str(row["profile_digest"]),
    )


async def insert(rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None) -> None:
    """New records or new versions of stored ones, committed before it returns; each row
    names every column but `version`, which is this call's."""
    if not rows:
        return
    version = time.time_ns()
    await (ch or _default_client()).insert(
        TABLE, [{**r, "version": version} for r in rows], settings=committed_insert_settings()
    )


async def _by_hashes(
    org: str,
    namespace: str,
    hashes: Sequence[str],
    where: str,
    tail: str,
    params: Mapping[str, Any],
    ch: _CHClient | None,
) -> list[Removal]:
    """The records of these address hashes matching `where`, read a slice of hashes at a
    time: a hash's records stay in one slice, so a `LIMIT ... BY` holds per slice."""
    if not hashes:
        return []
    with own_write_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE {_NS}"
            f" AND address_sha256 IN {{h:Array(FixedString(64))}} AND {where} {tail}",
            {"org": org, "ns": namespace, "h": sorted(set(hashes)), **params},
            "h",
        )
    return [removal(r) for r in rows]


async def latest(
    org: str, namespace: str, hashes: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Removal]:
    """Each address's newest privacy record that is not `cancelled`: never a source's
    retirement, which a removal request does not wait on."""
    found = await _by_hashes(
        org,
        namespace,
        hashes,
        "kind = 'privacy' AND state != 'cancelled'",
        "ORDER BY address_sha256, created_at DESC LIMIT 1 BY address_sha256",
        {},
        ch,
    )
    return {r.address_sha256: r for r in found}


async def records_of_cause(
    org: str, namespace: str, hashes: Sequence[str], cause: str, *, ch: _CHClient | None = None
) -> dict[str, Removal]:
    """Each address's newest open or `removed` record of `cause`: the one a privacy
    removal or a candidate count reuses."""
    found = await _by_hashes(
        org,
        namespace,
        hashes,
        "cause = {cause:String} AND state IN ('candidate', 'deferred', 'removed')",
        "ORDER BY address_sha256, created_at DESC LIMIT 1 BY address_sha256",
        {"cause": cause},
        ch,
    )
    return {r.address_sha256: r for r in found}


async def removed_records(
    org: str, namespace: str, hashes: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[Removal]]:
    """Every `removed` or `purged` record of each address, both kinds, newest first: a
    newer candidate, deferred or restorable record never hides a privacy removal. The
    bound holds per kind, since a source writes a restorable record per retirement."""
    found = await _by_hashes(
        org,
        namespace,
        hashes,
        "state IN ('removed', 'purged')",
        "ORDER BY address_sha256, created_at DESC"
        f" LIMIT {REMOVED_PER_ADDRESS} BY address_sha256, kind",
        {},
        ch,
    )
    out: dict[str, list[Removal]] = defaultdict(list)
    for r in found:
        out[r.address_sha256].append(r)
    return dict(out)


async def removals_where(
    org: str,
    namespace: str,
    *,
    state: str,
    kind: str = "",
    cause: str = "",
    change_id: str = "",
    source_name: str = "",
    after: Key = ("", ""),
    limit: int,
    ch: _CHClient | None = None,
) -> list[Removal]:
    """One page of the namespace's records in `state` after the key `after`, in key
    order; an empty filter applies none. At most `WHERE_MAX` a page."""
    if not 0 < limit <= WHERE_MAX:
        raise ValueError(f"removals_where answers 1 to {WHERE_MAX} records a page")
    given = {"kind": kind, "cause": cause, "change_id": change_id, "source_name": source_name}
    filters = "".join(f" AND {_WHERE_FILTERS[k]}" for k, v in given.items() if v)
    params = {_WHERE_PARAMS[k]: v for k, v in given.items() if v}
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE {_NS}"
            " AND (address_sha256, removal_id) > ({a_hash:String}, {a_id:String})"
            f" AND state = {{state:String}}{filters}"
            " ORDER BY address_sha256, removal_id LIMIT {lim:UInt32}",
            {
                "org": org,
                "ns": namespace,
                "a_hash": after[0],
                "a_id": after[1],
                "state": state,
                "lim": limit,
                **params,
            },
        )
    return [removal(r) for r in rows]


async def deferred_uris(
    org: str, namespace: str, *, source_name: str, ch: _CHClient | None = None
) -> set[str]:
    """The addresses of the source's records a legal hold deferred."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT source_uri FROM {TABLE} FINAL WHERE {_NS}"
        " AND state = 'deferred' AND source_name = {name:String} LIMIT {lim:UInt32}",
        {"org": org, "ns": namespace, "name": source_name, "lim": DEFERRED_URIS_MAX},
    )
    return {str(r["source_uri"]) for r in rows}


async def state_counts(
    org: str,
    namespace: str,
    *,
    cause: str,
    source_name: str,
    since: datetime,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """How many of the source's records of `cause` changed since `since` are in each state."""
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT state, count() AS n FROM {TABLE} FINAL WHERE {_NS}"
            " AND cause = {cause:String} AND source_name = {name:String}"
            " AND changed_at >= {since:DateTime64(3, 'UTC')}"
            f" GROUP BY state ORDER BY state LIMIT {len(STATES)}",
            {"org": org, "ns": namespace, "cause": cause, "name": source_name, "since": since},
        )
    return {str(r["state"]): int(r["n"]) for r in rows}


RETIREMENT_ROWS: Final = 128  # not a setting: (mechanism, cause) pairs one summary answers
# The records a retirement summary counts: removed, purged, or waiting on a legal hold.
_DECIDED: Final = "state IN ('removed', 'purged', 'deferred')"
# The source's records created in the window. The bound on `changed_at` follows, as a
# record enters each state no earlier than it was created; it lets the changed_at minmax
# index skip the granules whose records all changed before the window. Ordered by the
# address hash, those are the granules of the older parts no merge has joined to newer
# rows yet: a part merged across the window's start is read whole, and so is the
# namespace's whole prefix once its records sit in one part.
_SOURCE_WINDOW: Final = (
    f"{_NS} AND source_name = {{name:String}}"
    " AND created_at >= now64(3) - toIntervalDay({days:UInt16})"
    " AND changed_at >= now64(3) - toIntervalDay({days:UInt16})"
)
# Under FINAL, without the exact mode, which would read again every granule a kept one's
# key range meets: a key's newest version carries its newest `changed_at`, so a granule
# the index skips holds no version FINAL would pick inside the window. The state set
# index stays out, since a key's state is not ordered by its version.
_WINDOW_SETTINGS: Final = (
    " SETTINGS use_skip_indexes_if_final_exact_mode = 0, ignore_data_skipping_indices = 'state_set'"
)


@dataclass(frozen=True, slots=True)
class RetirementTally:
    mechanism: str  # '' for records written before records named one
    cause: str
    count: int
    last_at: datetime


@dataclass(frozen=True, slots=True)
class ListingRecord:
    at: datetime
    pass_id: str
    listing_count: int
    listing_digest: str
    profile_digest: str
    retired: int


async def retirement_summary(
    org: str, namespace: str, *, source_name: str, days: int, ch: _CHClient | None = None
) -> list[RetirementTally]:
    """The source's records created in the last `days` days that removed, purged or
    defer a document, counted per mechanism and cause, with the newest time of each."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT mechanism, cause, count() AS n, max(created_at) AS last_at FROM {TABLE} FINAL"
        f" WHERE {_SOURCE_WINDOW} AND {_DECIDED}"
        " GROUP BY mechanism, cause ORDER BY mechanism, cause LIMIT {lim:UInt32}"
        f"{_WINDOW_SETTINGS}",
        {"org": org, "ns": namespace, "name": source_name, "days": days, "lim": RETIREMENT_ROWS},
    )
    return [
        RetirementTally(str(r["mechanism"]), str(r["cause"]), int(r["n"]), r["last_at"])
        for r in rows
    ]


async def last_listing(
    org: str, namespace: str, *, source_name: str, days: int, ch: _CHClient | None = None
) -> ListingRecord | None:
    """The source's newest listing decision of the last `days` days that recorded its
    listing (a repository's deferral records none): its pass, the listing's size and
    digest, the profile digest and how many documents it retired."""
    row = await (ch or _default_client()).query_one(
        # Grouped by the whole listing, so two listings of one pass are never mixed.
        "SELECT pass_id, listing_count, listing_digest, profile_digest,"
        " countIf(state IN ('removed', 'purged')) AS retired, max(created_at) AS at"
        f" FROM {TABLE} FINAL WHERE {_SOURCE_WINDOW} AND mechanism = 'listing'"
        " AND listing_digest != ''"
        " GROUP BY pass_id, listing_count, listing_digest, profile_digest"
        f" ORDER BY at DESC LIMIT 1{_WINDOW_SETTINGS}",
        {"org": org, "ns": namespace, "name": source_name, "days": days},
    )
    if row is None:
        return None
    return ListingRecord(
        at=row["at"],
        pass_id=str(row["pass_id"]),
        listing_count=int(row["listing_count"]),
        listing_digest=str(row["listing_digest"]),
        profile_digest=str(row["profile_digest"]),
        retired=int(row["retired"]),
    )


async def deferred_namespaces(*, ch: _CHClient | None = None) -> dict[tuple[str, str], int]:
    """Every namespace holding a deferred record, with its newest version. No FINAL: a
    stale version only adds a namespace whose page is empty."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, max(version) AS v FROM {TABLE} WHERE state = 'deferred'"
        " GROUP BY org, namespace ORDER BY org, namespace LIMIT {lim:UInt32}",
        {"lim": DEFERRED_NAMESPACES_MAX},
    )
    return {(str(r["org"]), str(r["namespace"])): int(r["v"]) for r in rows}


# Deferred records no active hold of their namespace covers (a mirror's: its namespace's
# source targets): by the address, by any `source:` tag of its head, or by the source the
# record names. `{held_ns}` is the one namespace; a hold target of a kind this build does
# not know fails the statement.
_FREE: Final = f"NOT {covered_sql()}"


async def free_deferred(
    org: str,
    namespace: str,
    *,
    holds: Mapping[str, Any],
    after: Key,
    upto: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[Removal]:
    """One page of the namespace's deferred records no active hold covers, in key order
    after `after` and below the address hash `upto` ("g" sorts above every hash): what a
    hold release may run. `holds`: the namespace's hold parameters
    (`legal_holds.held_params_of`), read once for its pages. Read past every cache, as
    the holds are."""
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE {_NS} AND state = 'deferred'"
            " AND (address_sha256, removal_id) > ({a_hash:String}, {a_id:String})"
            f" AND address_sha256 < {{upto:String}} AND {_FREE}"
            " ORDER BY address_sha256, removal_id LIMIT {lim:UInt32}",
            {
                **holds,
                "ns": namespace,
                "a_hash": after[0],
                "a_id": after[1],
                "upto": upto,
                "lim": limit,
            },
        )
    return [removal(r) for r in rows]


async def stored(
    org: str, namespace: str, keys: Sequence[Key], *, ch: _CHClient | None = None
) -> dict[Key, dict[str, Any]]:
    """The stored head of each record key, every column a rewrite carries."""
    if not keys:
        return {}
    with own_write_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            f"SELECT {', '.join(_STORED)} FROM {TABLE} FINAL WHERE {_NS} AND {_KEYS}",
            {"org": org, "ns": namespace, "keys": sorted(set(keys))},
            "keys",
        )
    return {(_text(r["address_sha256"]), str(r["removal_id"])): r for r in rows}


def _text(value: Any) -> str:
    """A FixedString column as read (bytes) or as bound (str), as text."""
    return value.decode() if isinstance(value, bytes) else str(value)


def rewritten(row: Mapping[str, Any], **changes: Any) -> dict[str, Any]:
    """A new version of a stored record: every column carried and `changes` replaced.
    `changed_at` is when the record entered its state: now when `changes` moves the
    state, kept when it does not (a retried removal keeps its removal time, which the
    purge lag and the vector window's close count from). A record written before
    records named a mechanism takes its cause's."""
    moved = changes.get("state", row["state"]) != row["state"]
    unnamed = not row["mechanism"] and row["cause"] in MECHANISM_OF_CAUSE
    return {
        **{c: row[c] for c in _STORED},
        **({"changed_at": utc_now()} if moved else {}),
        **({"mechanism": MECHANISM_OF_CAUSE[row["cause"]]} if unnamed else {}),
        **changes,
    }


async def rewrite(
    org: str,
    namespace: str,
    records: Sequence[Removal],
    *,
    state: str,
    hold_ids: Sequence[int] | None,
    pass_id: str | None,
    ch: _CHClient | None = None,
) -> set[Key]:
    """A new version of each record in `state`, every other column carried; `hold_ids`
    and `pass_id` replaced unless None. Only a record whose stored row is still in the
    state it was read in is written: one another writer moved since (a removal over a
    candidate being cancelled) or with no stored row is left. Answers the keys written."""
    read = {(r.address_sha256, r.removal_id): r.state for r in records}
    heads = await stored(org, namespace, list(read), ch=ch)
    changes: dict[str, Any] = {"state": state}
    if hold_ids is not None:
        changes["hold_ids"] = [int(h) for h in hold_ids]
    if pass_id is not None:
        changes["pass_id"] = pass_id
    kept = {key: row for key, row in heads.items() if row["state"] == read.get(key)}
    await insert([rewritten(row, **changes) for row in kept.values()], ch=ch)
    return set(kept)


async def due_for_purge(
    after: tuple[str, str, str, str], limit: int, *, ch: _CHClient | None = None
) -> list[tuple[str, str, Removal]]:
    """The purge worker's walk, org-wide: privacy records in state `removed` after the
    key `after` (org, namespace, hash, removal id), in key order, with their scope."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, {_COLUMNS} FROM {TABLE} FINAL"
        " WHERE (org, namespace, address_sha256, removal_id)"
        " > {after:Tuple(String, String, String, String)}"
        " AND kind = 'privacy' AND state = 'removed'"
        " ORDER BY org, namespace, address_sha256, removal_id LIMIT {lim:UInt32}",
        {"after": tuple(after), "lim": limit},
    )
    return [(str(r["org"]), str(r["namespace"]), removal(r)) for r in rows]


async def oldest_removed_age_s(*, ch: _CHClient | None = None) -> float:
    """Seconds since the oldest privacy record still `removed` changed state; 0 with none."""
    row = await (ch or _default_client()).query_one(
        "SELECT if(count() = 0, 0, dateDiff('millisecond', min(changed_at), now64(3)))"
        f" AS age_ms FROM {TABLE} FINAL WHERE kind = 'privacy' AND state = 'removed'"
    )
    return max(0.0, int((row or {}).get("age_ms") or 0) / 1000)


@dataclass(frozen=True, slots=True)
class FinishedKey:
    org: str
    namespace: str
    address_sha256: str
    removal_id: str
    changed_at: datetime


async def expired_finished_keys(
    *, limit: int = FINISHED_PAGE, ch: _CHClient | None = None
) -> tuple[datetime, list[FinishedKey]]:
    """The cutoff, 120 days before now on ClickHouse's clock, and the oldest page of
    finished records changed before it, org-wide. It reads the sort key, `version`,
    `state`, `kind` and `changed_at` of every org's records: ordered by the address
    hash, merged parts' granules span every time, so the minmax index skips little."""
    client = ch or _default_client()
    row = await client.query_one(
        "SELECT now64(3, 'UTC') - toIntervalDay({days:UInt32}) AS cut",
        {"days": FINISHED_KEPT.days},
    )
    assert row is not None  # a SELECT of one expression answers one row
    cut: datetime = row["cut"]
    rows = await client.query_all(
        "SELECT org, namespace, toString(address_sha256) AS address_sha256, removal_id,"
        f" changed_at FROM {TABLE} FINAL WHERE {_FINISHED}"
        " AND changed_at < {cut:DateTime64(3, 'UTC')} ORDER BY changed_at LIMIT {lim:UInt32}",
        {"cut": cut, "lim": limit},
    )
    return cut, [
        FinishedKey(
            str(r["org"]),
            str(r["namespace"]),
            str(r["address_sha256"]),
            str(r["removal_id"]),
            r["changed_at"],
        )
        for r in rows
    ]


def _key_widths(key: Key) -> tuple[int]:
    return (ch_params.rendered_width(key),)


async def delete_finished(
    org: str,
    namespace: str,
    keys: Sequence[Key],
    *,
    cut: datetime,
    ch: _CHClient | None = None,
) -> int:
    """Delete every version of these finished records of one namespace changed before
    `cut`, the selection's own cutoff: no state predicate, so every older version of a
    key goes, and a version written since (a re-deferred `hold:<cause>` key) keeps its
    newer `changed_at` and stays. Not waited for: nothing reads it back, and a key left
    on disk is selected again. Answers the keys sent."""
    client = ch or _default_client()
    sent = 0
    for start in range(0, len(keys), DELETE_KEYS):
        for part in ch_params.chunks_multi(
            list(keys[start : start + DELETE_KEYS]), widths=_key_widths
        ):
            await client.execute(
                f"DELETE FROM {TABLE} WHERE {_NS} AND {_KEYS}"
                " AND changed_at < {cut:DateTime64(3, 'UTC')}"
                " SETTINGS lightweight_deletes_sync = 0",
                {"org": org, "ns": namespace, "keys": part, "cut": cut},
            )
            sent += len(part)
    return sent
