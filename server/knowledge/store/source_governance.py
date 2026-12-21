"""What source governance reads of a source's documents, and its per-source state row
(docs/architecture/source-governance.md). The statements here select and count; every
removal is decided in Python on the document's head.

A document's item time and type are read in SQL as `lineage.item_time_of` and
`lineage.item_type_of` read them in Python (`ITEM_TIME_SQL`, `ITEM_TYPE_SQL`;
tests/unit/test_source_governance_sql.py runs both over the same metadata).

The governance row is one `loom.code_index_state` row per source,
`knowledge_source_governance:<name>`, its value the source id it was written for. Every
write re-reads it under the namespace's sources lease and applies a delta
(`update_state`), so no writer puts back an older copy.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from server.core import ch_params
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import ScopeTooLargeError
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.source_controls import (
    GOVERNANCE_KEY_PREFIX,
    Item,
    StateDelta,
    Thread,
    apply_state_delta,
    utc_instant,
)
from server.knowledge.domain.source_rules import TurnHeader
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, json_object

STATE_TABLE = "loom.code_index_state"
# The documents past the cut-off one retention preview reads; past it the preview refuses,
# so a source above it (its documents bound has no ceiling) sets a long retention first and
# shortens it in steps.
PLAN_ROWS = 200_000  # not a setting: the rows one preview plans in memory
_PASS_ORDER_READ = 100_000  # not a setting: one row per governed source of the deployment


def _time_sql(key: str) -> str:
    """The time `metadata` holds at `key`, NULL when it does not parse or falls outside
    lineage.item_time_of's bound; a comparison with NULL keeps NULL. A JSON string only,
    as item_time_of reads it: JSONExtractString answers a number's digits, which the
    parse would read as a Unix time."""
    raw = f"if(JSONType(metadata, '{key}') = 'String', JSONExtractString(metadata, '{key}'), '')"
    parsed = f"parseDateTime64BestEffortOrNull({raw}, 3, 'UTC')"
    return (
        f"if({parsed} >= toDateTime64('1970-01-01 00:00:00', 3, 'UTC') "
        f"AND {parsed} < toDateTime64('2100-01-01 00:00:00', 3, 'UTC'), {parsed}, NULL)"
    )


ITEM_TIME_SQL = _time_sql("source_modified_at")
ITEM_TYPE_SQL = (
    "multiIf(JSONExtractString(metadata, 'source_item_type') IN "
    "('meeting_transcript', 'slack_thread', 'slack_channel_day', "
    "'other_document', 'pr_description'), "
    "JSONExtractString(metadata, 'source_item_type'), "
    "JSONExtractString(metadata, 'ingested_format') = 'transcript', 'meeting_transcript', "
    "'other_document')"
)
# The source's own live copies, as `store.sources.source_documents` filters them; the
# source tag is served by the `tags_bloom` skip index.
OWN_COPIES = (
    "FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND has(tags, {tag:String}) "
    "AND actor = {actor:String} AND superseded_at IS NULL"
)
_ITEMS = (
    f"SELECT source_uri, {ITEM_TIME_SQL} AS item_time, {ITEM_TYPE_SQL} AS item_type {OWN_COPIES}"
)
# A chat thread's first message time, as the sync writes it, bounded as its item time is.
FIRST_AT_SQL = _time_sql("source_first_message_at")
# The source's chat threads: a channel-day is kept or removed whole, never rewritten.
_THREADS = (
    f"SELECT source_uri, tags, {FIRST_AT_SQL} AS first_at, {ITEM_TIME_SQL} AS item_time "
    f"{OWN_COPIES} AND JSONExtractString(metadata, 'source_item_type') = 'slack_thread'"
)
# A thread retention rewrites: its first message past the cut-off, its last within it.
_STRADDLES = (
    "first_at < {cutoff:DateTime64(3, 'UTC')} AND item_time >= {cutoff:DateTime64(3, 'UTC')}"
)
_TOO_LARGE = (
    f"This source holds more than {PLAN_ROWS:,} documents in scope past the cut-off, more "
    "than one preview reads; nothing was changed. Set a longer retention first and shorten "
    "it in steps."
)


def _items(rows: Sequence[Mapping[str, Any]]) -> list[Item]:
    return [
        Item(
            str(r["source_uri"]),
            utc_instant(t) if isinstance(t := r.get("item_time"), datetime) else None,
            str(r["item_type"]),
        )
        for r in rows
    ]


def own_params(org: str, namespace: str, tag: str, **more: Any) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "tag": tag, "actor": SYNC_WORKER_ACTOR, **more}


async def plan_items(
    org: str,
    namespace: str,
    tag: str,
    *,
    types: Sequence[str],
    cutoff: datetime,
    ch: _CHClient | None = None,
) -> tuple[list[Item], int]:
    """The source's in-scope items past `cutoff`, in address order, and how many in-scope
    items have no item time: those are never deleted, so they are counted, not read.
    ScopeTooLargeError past PLAN_ROWS items past `cutoff`."""
    client = ch or _default_client()
    params = own_params(org, namespace, tag, types=list(types), cutoff=cutoff, limit=PLAN_ROWS + 1)
    rows = await client.query_all(
        f"SELECT source_uri, item_time, item_type FROM ({_ITEMS}) "
        "WHERE item_type IN {types:Array(String)} AND item_time < {cutoff:DateTime64(3, 'UTC')} "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params=params,
    )
    if len(rows) > PLAN_ROWS:
        raise ScopeTooLargeError(_TOO_LARGE)
    unknown = await client.query_one(
        f"SELECT count() AS n FROM ({_ITEMS}) "
        "WHERE item_type IN {types:Array(String)} AND item_time IS NULL",
        params=params,
    )
    return _items(rows), int((unknown or {}).get("n") or 0)


class Counts(NamedTuple):
    unknown_time: int
    past: int
    past_held: int
    # Held chat threads whose first message is past the cut-off and whose last is not.
    straddling_held: int = 0


async def counts(
    org: str,
    namespace: str,
    tag: str,
    *,
    types: Sequence[str],
    cutoff: datetime,
    held: Sequence[str] = (),
    whole_source_held: bool = False,
    threads: bool = False,
    held_tags: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> Counts:
    """In-scope items with no item time, past `cutoff`, and past it among the `held`
    addresses (all of them when a hold covers the whole source); with `threads`, the
    held chat threads whose first message is past `cutoff` and whose last is not, which
    retention leaves as they are: by address, or tagged with one of `held_tags` (the
    held sources' tags), as the thread page leaves them out. One statement, and one more
    for each further list of addresses one parameter carries; with `threads` and a hold,
    as many again."""
    client = ch or _default_client()
    parts = [] if whole_source_held else list(ch_params.chunks(sorted(set(held))))
    unknown = past = past_held = 0
    for i, part in enumerate(parts or [[]]):
        row = await client.query_one(
            "SELECT countIf(item_time IS NULL) AS unknown_time, "
            "countIf(item_time < {cutoff:DateTime64(3, 'UTC')}) AS past, "
            "countIf(item_time < {cutoff:DateTime64(3, 'UTC')} "
            "AND source_uri IN {held:Array(String)}) AS past_held "
            f"FROM ({_ITEMS}) WHERE item_type IN {{types:Array(String)}}",
            params=own_params(org, namespace, tag, types=list(types), cutoff=cutoff, held=part),
        )
        row = row or {}
        if i == 0:
            unknown, past = int(row.get("unknown_time") or 0), int(row.get("past") or 0)
        past_held += int(row.get("past_held") or 0)
    straddling = 0
    tags = sorted({*held_tags, *([tag] if whole_source_held else [])})
    if threads and (parts or tags):
        # A tagged thread is counted by the first statement alone, an address by its own.
        for i, part in enumerate(parts or [[]]):
            found = await client.query_one(
                "SELECT countIf(hasAny(tags, {held_tags:Array(String)})) AS by_tag, "
                "countIf(source_uri IN {held:Array(String)} "
                "AND NOT hasAny(tags, {held_tags:Array(String)})) AS by_uri "
                f"FROM ({_THREADS}) WHERE {_STRADDLES}",
                params=own_params(org, namespace, tag, cutoff=cutoff, held=part, held_tags=tags),
            )
            found = found or {}
            straddling += int(found.get("by_uri") or 0) + (
                int(found.get("by_tag") or 0) if i == 0 else 0
            )
    return Counts(unknown, past, past if whole_source_held else past_held, straddling)


async def retention_page(
    org: str,
    namespace: str,
    tag: str,
    name: str,
    *,
    types: Sequence[str],
    cutoff: datetime,
    after: tuple[datetime, str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[Item]:
    """Items past `cutoff` not already deferred for retention, oldest first, after the
    keyset `after` (item time, address)."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, item_time, item_type FROM ({_ITEMS}) "
        "WHERE item_type IN {types:Array(String)} "
        "AND item_time IS NOT NULL AND item_time < {cutoff:DateTime64(3, 'UTC')} "
        "AND (item_time, source_uri) > ({after_time:DateTime64(3, 'UTC')}, {after_uri:String}) "
        "AND source_uri NOT IN ("
        "SELECT source_uri FROM loom.document_removals FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_name = {name:String} AND state = 'deferred' AND cause = 'retention') "
        "ORDER BY item_time, source_uri LIMIT {limit:UInt32}",
        params=own_params(
            org,
            namespace,
            tag,
            name=name,
            types=list(types),
            cutoff=cutoff,
            after_time=after[0],
            after_uri=after[1],
            limit=max(0, int(limit)),
        ),
    )
    return _items(rows)


def _threads(rows: Sequence[Mapping[str, Any]]) -> list[Thread]:
    return [
        Thread(
            str(r["source_uri"]),
            utc_instant(r["first_at"]),
            utc_instant(r["item_time"]),
            tuple(r.get("tags") or ()),
        )
        for r in rows
    ]


async def thread_page(
    org: str,
    namespace: str,
    tag: str,
    *,
    cutoff: datetime,
    after: tuple[datetime, str],
    limit: int,
    held: Sequence[str] = (),
    held_tags: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[Thread]:
    """The source's chat threads whose first message is past `cutoff` and whose last is
    not, by first message time and address after the keyset `after`: none of the `held`
    addresses nor of a document tagged with one of `held_tags`, so held threads never
    fill a page."""
    held_sql, held_params = ch_params.none_of("source_uri", sorted(set(held)), "held")
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, first_at, item_time FROM ({_THREADS} "
        "AND NOT hasAny(tags, {held_tags:Array(String)})) "
        f"WHERE {_STRADDLES} "
        "AND (first_at, source_uri) > ({after_time:DateTime64(3, 'UTC')}, {after_uri:String}) "
        f"AND {held_sql} ORDER BY first_at, source_uri LIMIT {{limit:UInt32}}",
        params=own_params(
            org,
            namespace,
            tag,
            cutoff=cutoff,
            after_time=after[0],
            after_uri=after[1],
            limit=max(0, int(limit)),
            held_tags=sorted(set(held_tags)),
            **held_params,
        ),
    )
    return _threads(rows)


async def plan_threads(
    org: str,
    namespace: str,
    tag: str,
    *,
    first_before: datetime,
    last_from: datetime,
    ch: _CHClient | None = None,
) -> list[Thread]:
    """The source's chat threads with a first message before `first_before` and a last
    one at or after `last_from`, in address order, each with its tags (what hold coverage
    tests): every thread a preview's buckets may count as shortened. ScopeTooLargeError
    past PLAN_ROWS."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, tags, first_at, item_time FROM ({_THREADS}) "
        "WHERE first_at < {first_before:DateTime64(3, 'UTC')} "
        "AND item_time >= {last_from:DateTime64(3, 'UTC')} "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params=own_params(
            org,
            namespace,
            tag,
            first_before=first_before,
            last_from=last_from,
            limit=PLAN_ROWS + 1,
        ),
    )
    if len(rows) > PLAN_ROWS:
        raise ScopeTooLargeError(_TOO_LARGE)
    return _threads(rows)


class StoredItem(NamedTuple):
    uri: str
    title: str
    revision: int
    metadata: dict[str, Any]  # {} when it does not decode
    content: str  # the first characters read (a part type's row: more), '' when not read
    content_cut: bool  # the content is longer than what was read
    chars: int | None = None  # the content's length in characters; None when not read


def _copy_columns(content_head: int, part_types: Sequence[str], with_chars: bool) -> str:
    """A copies read's columns: the document's own, its content's length with
    `with_chars`, then for a kind's builders the first `content_head` characters of its
    content (`part_head` for a row of one of `part_types`) and whether the content is
    longer."""
    columns = "source_uri, title, revision, metadata"
    if with_chars:
        columns += ", lengthUTF8(content) AS chars"
    if part_types:
        width = (
            "if(JSONExtractString(metadata, 'source_item_type') IN {part_types:Array(String)}, "
            "{part_head:UInt32}, {head:UInt32})"
        )
    elif content_head > 0:
        width = "{head:UInt32}"
    else:
        return columns
    return (
        f"{columns}, substringUTF8(content, 1, {width}) AS content_head, "
        f"lengthUTF8(content) > {width} AS content_cut"
    )


def _content_params(content_head: int, part_types: Sequence[str], part_head: int) -> dict[str, Any]:
    return {
        "head": max(0, int(content_head)),
        "part_types": list(part_types),
        "part_head": max(0, int(part_head)),
    }


def _stored_item(r: Mapping[str, Any]) -> StoredItem:
    return StoredItem(
        str(r["source_uri"]),
        str(r.get("title") or ""),
        int(r.get("revision") or 0),
        json_object(str(r.get("metadata") or "")),
        str(r.get("content_head") or ""),
        bool(r.get("content_cut")),
        int(r["chars"]) if r.get("chars") is not None else None,
    )


async def stored_items(
    org: str,
    namespace: str,
    tag: str,
    *,
    after: str,
    page: int,
    content_head: int = 0,
    part_types: Sequence[str] = (),
    part_head: int = 0,
    with_chars: bool = False,
    ch: _CHClient | None = None,
) -> list[StoredItem]:
    """One keyset page of the source's live copies by address: the document's own columns,
    with the first `content_head` characters of its content when asked (`part_head` for
    a row of one of `part_types`), and its content's length with `with_chars`."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_copy_columns(content_head, part_types, with_chars)} {OWN_COPIES} "
        "AND source_uri > {after:String} ORDER BY source_uri LIMIT {page:UInt32}",
        params=own_params(
            org,
            namespace,
            tag,
            after=after,
            page=max(0, int(page)),
            **_content_params(content_head, part_types, part_head),
        ),
    )
    return [_stored_item(r) for r in rows]


async def stored_addresses(
    org: str, namespace: str, tag: str, *, after: str, page: int, ch: _CHClient | None = None
) -> list[str]:
    """One keyset page of the addresses of the source's live copies, as `stored_items`
    pages them. A decision statement: a short page leaves a copy a removal for good
    should reach."""
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT source_uri {OWN_COPIES} "
            "AND source_uri > {after:String} ORDER BY source_uri LIMIT {page:UInt32}",
            params=own_params(org, namespace, tag, after=after, page=max(0, int(page))),
        )
    return [str(r["source_uri"]) for r in rows]


async def stored_copies(
    org: str,
    namespace: str,
    tag: str,
    uris: Sequence[str],
    *,
    content_head: int = 0,
    part_types: Sequence[str] = (),
    part_head: int = 0,
    with_chars: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, StoredItem]:
    """{address: its live copy} of those among `uris` that are the source's own, its
    content read as `stored_items` reads it: one keyed statement for each list of
    addresses a parameter carries."""
    client = ch or _default_client()
    out: dict[str, StoredItem] = {}
    for part in ch_params.chunks(sorted(set(uris))):
        rows = await client.query_all(
            f"SELECT {_copy_columns(content_head, part_types, with_chars)} {OWN_COPIES} "
            "AND source_uri IN {uris:Array(String)} LIMIT {cap:UInt32}",
            params=own_params(
                org,
                namespace,
                tag,
                uris=part,
                cap=len(part),
                **_content_params(content_head, part_types, part_head),
            ),
        )
        out.update((str(r["source_uri"]), _stored_item(r)) for r in rows)
    return out


async def turn_headers(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, TurnHeader]:
    """{address: the header of its newest turn-map row}, absent when it has none. The
    newest row, not the live revision's: a speaker erasure writes a new row without the
    person, and the topic is never in document metadata."""
    client = ch or _default_client()
    out: dict[str, TurnHeader] = {}
    for part in ch_params.chunks(sorted(set(uris))):
        rows = await client.query_all(
            "SELECT source_uri, topic, participant_emails, speaker_keys "
            "FROM loom.discussion_turns FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_uri IN {uris:Array(String)} "
            "ORDER BY source_uri, revision DESC LIMIT 1 BY source_uri LIMIT {cap:UInt32}",
            params={"org": org, "ns": namespace, "uris": part, "cap": len(part)},
        )
        for r in rows:
            out[str(r["source_uri"])] = TurnHeader(
                str(r.get("topic") or ""),
                tuple(str(e) for e in r.get("participant_emails") or ()),
                tuple(str(k) for k in r.get("speaker_keys") or ()),
            )
    return out


_DEFERRED_READ = 100_000  # not a setting: a bound on one statement


class DeferredRule(NamedTuple):
    uri: str
    source_name: str
    rule_id: str  # the rule that last swept the document


async def deferred_rule_removals(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[DeferredRule]]:
    """{namespace: its removals a rule deferred on a hold}."""
    rows = await (ch or _default_client()).query_all(
        "SELECT namespace, source_uri, source_name, rule_id FROM loom.document_removals FINAL "
        "WHERE org = {org:String} AND namespace IN {namespaces:Array(String)} "
        f"AND state = 'deferred' AND cause = 'rule' LIMIT {_DEFERRED_READ}",
        params={"org": org, "namespaces": sorted(set(namespaces))},
    )
    out: dict[str, list[DeferredRule]] = {}
    for r in rows:
        record = DeferredRule(
            str(r["source_uri"]), str(r.get("source_name") or ""), str(r.get("rule_id") or "")
        )
        out.setdefault(str(r["namespace"]), []).append(record)
    return out


class StoredState(NamedTuple):
    source_id: str  # the source id the row was written for
    detail: dict[str, Any]  # {} when it does not decode


def state_key(name: str) -> str:
    return GOVERNANCE_KEY_PREFIX + name


async def read_states(
    org: str, namespace: str, names: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, StoredState]:
    """{name: its governance row} of the sources among `names` that have one."""
    client = ch or _default_client()
    out: dict[str, StoredState] = {}
    for part in ch_params.chunks(sorted({state_key(n) for n in names})):
        rows = await client.query_all(
            f"SELECT state_key, state_value, detail FROM {STATE_TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND state_key IN {keys:Array(String)} LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "keys": part, "limit": len(part)},
        )
        for r in rows:
            out[str(r["state_key"]).removeprefix(GOVERNANCE_KEY_PREFIX)] = _stored(r)
    return out


async def read_states_across(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], StoredState]:
    """{(namespace, name): its governance row} of the sources among `keys` that have one,
    over any number of namespaces: one statement for each list of keys a parameter
    carries."""
    client = ch or _default_client()
    out: dict[tuple[str, str], StoredState] = {}
    for part in ch_params.chunks(sorted({(ns, state_key(n)) for ns, n in keys})):
        rows = await client.query_all(
            f"SELECT namespace, state_key, state_value, detail FROM {STATE_TABLE} FINAL "
            "WHERE org = {org:String} "
            "AND (namespace, state_key) IN {keys:Array(Tuple(String, String))} "
            "LIMIT {limit:UInt32}",
            params={"org": org, "keys": part, "limit": len(part)},
        )
        for r in rows:
            name = str(r["state_key"]).removeprefix(GOVERNANCE_KEY_PREFIX)
            out[(str(r["namespace"]), name)] = _stored(r)
    return out


def _stored(r: Mapping[str, Any]) -> StoredState:
    return StoredState(str(r.get("state_value") or ""), json_object(str(r.get("detail") or "")))


def _row(
    org: str, namespace: str, name: str, source_id: str, detail: dict[str, Any]
) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "state_key": state_key(name),
        "state_value": source_id,
        "detail": json.dumps(detail, sort_keys=True),
        "updated_at": naive_utc_now_seconds(),
    }


async def update_state(
    org: str,
    namespace: str,
    name: str,
    *,
    source_id: str,
    delta: StateDelta,
    ch: _CHClient | None = None,
) -> dict[str, Any]:
    """The one writer of a governance row; the caller holds the sources lease. Re-reads the
    row, applies `delta`, writes the whole row (its version the column default): two keyed
    statements. Answers the detail written."""
    updated = await update_states(org, namespace, {name: (source_id, delta)}, ch=ch)
    return updated[name]


async def update_states(
    org: str,
    namespace: str,
    deltas: Mapping[str, tuple[str, StateDelta]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """update_state for several sources of one namespace ({name: (source_id, delta)}): one
    re-read of every named row, one insert of every row; two keyed statements whatever the
    count."""
    if not deltas:
        return {}
    client = ch or _default_client()
    with sequential_reads():
        stored = await read_states(org, namespace, list(deltas), ch=client)
    written: dict[str, dict[str, Any]] = {}
    for name, (source_id, delta) in deltas.items():
        row = stored.get(name)
        written[name] = apply_state_delta(
            row.detail if row else None, row.source_id if row else "", source_id, delta
        )
    await client.insert(
        STATE_TABLE,
        [_row(org, namespace, n, deltas[n][0], d) for n, d in written.items()],
    )
    return written


class OrderRow(NamedTuple):
    source_id: str  # the source id the row was written for
    pass_at: datetime | None  # None for a row that does not decode
    unsettled: int  # ids in `unsettled`
    more: bool  # the last visit left removals
    blocked: int  # reasons governance found at its last visit
    owed: int  # thread purges in `purge_owed`


async def pass_order(*, ch: _CHClient | None = None) -> dict[tuple[str, str, str], OrderRow]:
    """(org, namespace, name) -> its governance row's order fields: one keys-only statement
    over the deployment."""
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, substring(state_key, 29) AS source_name, "
        "state_value AS source_id, "
        "parseDateTime64BestEffortOrNull(JSONExtractString(detail, 'pass_at'), 3, 'UTC') "
        "AS pass_at, "
        "JSONLength(detail, 'unsettled') AS unsettled, JSONExtractBool(detail, 'more') AS more, "
        "JSONLength(detail, 'blocked') AS blocked, JSONLength(detail, 'purge_owed') AS owed "
        f"FROM {STATE_TABLE} FINAL WHERE startsWith(state_key, 'knowledge_source_governance:') "
        f"LIMIT {_PASS_ORDER_READ}"
    )
    out: dict[tuple[str, str, str], OrderRow] = {}
    for r in rows:
        at = r.get("pass_at")
        out[(str(r["org"]), str(r["namespace"]), str(r["source_name"]))] = OrderRow(
            str(r.get("source_id") or ""),
            (at.replace(tzinfo=UTC) if at.tzinfo is None else at)
            if isinstance(at, datetime)
            else None,
            int(r.get("unsettled") or 0),
            bool(r.get("more")),
            int(r.get("blocked") or 0),
            int(r.get("owed") or 0),
        )
    return out
