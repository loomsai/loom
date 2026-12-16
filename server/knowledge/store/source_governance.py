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
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import ScopeTooLargeError
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.assigned_source import MAX_DOCUMENTS_CEILING
from server.knowledge.domain.source_controls import (
    GOVERNANCE_KEY_PREFIX,
    Item,
    StateDelta,
    apply_state_delta,
    utc_instant,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, json_object

STATE_TABLE = "loom.code_index_state"
# not a setting: the `le` of knowledge_source_max_documents; past it a preview refuses
PLAN_ROWS = MAX_DOCUMENTS_CEILING
_PASS_ORDER_READ = 100_000  # not a setting: one row per governed source of the deployment

# A JSON string only, as lineage.item_time_of reads it: JSONExtractString answers a number's
# digits, which the parse would read as a Unix time.
_RAW_TIME = (
    "if(JSONType(metadata, 'source_modified_at') = 'String', "
    "JSONExtractString(metadata, 'source_modified_at'), '')"
)
_PARSED_TIME = f"parseDateTime64BestEffortOrNull({_RAW_TIME}, 3, 'UTC')"
# The same bound as lineage.item_time_of; a comparison with NULL keeps NULL.
ITEM_TIME_SQL = (
    f"if({_PARSED_TIME} >= toDateTime64('1970-01-01 00:00:00', 3, 'UTC') "
    f"AND {_PARSED_TIME} < toDateTime64('2100-01-01 00:00:00', 3, 'UTC'), {_PARSED_TIME}, NULL)"
)
ITEM_TYPE_SQL = (
    "multiIf(JSONExtractString(metadata, 'source_item_type') IN "
    "('meeting_transcript', 'slack_thread', 'slack_channel_day', 'other_document'), "
    "JSONExtractString(metadata, 'source_item_type'), "
    "JSONExtractString(metadata, 'ingested_format') = 'transcript', 'meeting_transcript', "
    "'other_document')"
)
# The source's own live copies, as `store.sources.source_documents` filters them; the
# source tag is served by the `tags_bloom` skip index.
_OWN = (
    "FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND has(tags, {tag:String}) "
    "AND actor = {actor:String} AND superseded_at IS NULL"
)
_ITEMS = f"SELECT source_uri, {ITEM_TIME_SQL} AS item_time, {ITEM_TYPE_SQL} AS item_type {_OWN}"
_TOO_LARGE = (
    f"This source holds more than {PLAN_ROWS:,} documents in scope, more than one preview "
    "reads; nothing was changed."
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


def _params(org: str, namespace: str, tag: str, **more: Any) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "tag": tag, "actor": SYNC_WORKER_ACTOR, **more}


async def plan_items(
    org: str,
    namespace: str,
    tag: str,
    *,
    types: Sequence[str],
    cutoff: datetime,
    ch: _CHClient | None = None,
) -> list[Item]:
    """The source's in-scope items past `cutoff`, and those with no item time (counted,
    never deleted), in address order. ScopeTooLargeError past PLAN_ROWS."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, item_time, item_type FROM ({_ITEMS}) "
        "WHERE item_type IN {types:Array(String)} "
        "AND (item_time IS NULL OR item_time < {cutoff:DateTime64(3, 'UTC')}) "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params=_params(org, namespace, tag, types=list(types), cutoff=cutoff, limit=PLAN_ROWS + 1),
    )
    if len(rows) > PLAN_ROWS:
        raise ScopeTooLargeError(_TOO_LARGE)
    return _items(rows)


class Counts(NamedTuple):
    unknown_time: int
    past: int
    past_held: int


async def counts(
    org: str,
    namespace: str,
    tag: str,
    *,
    types: Sequence[str],
    cutoff: datetime,
    held: Sequence[str] = (),
    whole_source_held: bool = False,
    ch: _CHClient | None = None,
) -> Counts:
    """In-scope items with no item time, past `cutoff`, and past it among the `held`
    addresses (all of them when a hold covers the whole source). One statement, and one
    more for each further list of addresses one parameter carries."""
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
            params=_params(org, namespace, tag, types=list(types), cutoff=cutoff, held=part),
        )
        row = row or {}
        if i == 0:
            unknown, past = int(row.get("unknown_time") or 0), int(row.get("past") or 0)
        past_held += int(row.get("past_held") or 0)
    return Counts(unknown, past, past if whole_source_held else past_held)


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
        params=_params(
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


async def pass_order(*, ch: _CHClient | None = None) -> dict[tuple[str, str, str], OrderRow]:
    """(org, namespace, name) -> its governance row's order fields: one keys-only statement
    over the deployment."""
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, substring(state_key, 29) AS source_name, "
        "state_value AS source_id, "
        "parseDateTime64BestEffortOrNull(JSONExtractString(detail, 'pass_at'), 3, 'UTC') "
        "AS pass_at, "
        "JSONLength(detail, 'unsettled') AS unsettled, JSONExtractBool(detail, 'more') AS more, "
        "JSONLength(detail, 'blocked') AS blocked "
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
        )
    return out
