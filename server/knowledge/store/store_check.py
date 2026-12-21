"""The statements of a recording source's store check and follow-the-store sweeps
(docs/architecture/source-governance.md, "Follow-the-store"): its state row, the
deployment-wide read of every such row, and the page of stored transcripts a slice asks
the store about.

The state row is one `loom.code_index_state` row per source,
`knowledge_source_store_check:<name>` (`domain.store_check`), its value the source id it
was written for. Every write is made under the namespace's sources lease after a re-read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.core import ch_params
from server.core.datetimes import naive_utc_now_seconds
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.source_controls import utc_instant
from server.knowledge.domain.store_check import STATE_KEY_PREFIX, state_key
from server.knowledge.store.source_governance import (
    ITEM_TIME_SQL,
    OWN_COPIES,
    STATE_TABLE,
    own_params,
)

# not a setting: the store check rows the worker reads in one pass
DISCOVERY_READ = 10_000
PAGE = 500  # not a setting: stored transcripts one statement reads


class StoredCheck(NamedTuple):
    source_id: str  # the source id the row was written for
    detail: str  # the JSON as stored ('' for an emptied row)


class CheckRow(NamedTuple):
    org: str
    namespace: str
    name: str
    stored: StoredCheck


class Transcript(NamedTuple):
    uri: str
    title: str
    uuid: str  # the meeting instance's uuid (`metadata.ingested_from`)
    meeting_id: str  # `metadata.source_meeting_id`, '' when the sync wrote none
    item_time: datetime | None


def _stored(r: Mapping[str, Any]) -> StoredCheck:
    return StoredCheck(str(r.get("state_value") or ""), str(r.get("detail") or ""))


async def read_checks(
    org: str, namespace: str, names: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, StoredCheck]:
    """{name: its store check row} of the sources among `names` that have one: one
    statement for each list of keys a parameter carries."""
    client = ch or _default_client()
    out: dict[str, StoredCheck] = {}
    for part in ch_params.chunks(sorted({state_key(n) for n in names})):
        rows = await client.query_all(
            f"SELECT state_key, state_value, detail FROM {STATE_TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND state_key IN {keys:Array(String)} LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "keys": part, "limit": len(part)},
        )
        for r in rows:
            out[str(r["state_key"]).removeprefix(STATE_KEY_PREFIX)] = _stored(r)
    return out


async def write_checks(
    org: str,
    namespace: str,
    rows: Mapping[str, StoredCheck],
    *,
    ch: _CHClient | None = None,
) -> None:
    """The caller holds the sources lease and read the rows it replaces: one insert of
    every row ({name: (source id, detail)}), its version the column default."""
    if not rows:
        return
    now = naive_utc_now_seconds()
    await (ch or _default_client()).insert(
        STATE_TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "state_key": state_key(name),
                "state_value": row.source_id,
                "detail": row.detail,
                "updated_at": now,
            }
            for name, row in rows.items()
        ],
    )


async def check_rows(*, ch: _CHClient | None = None) -> list[CheckRow]:
    """Every store check row written for a source id (a removal empties its row): one
    statement."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, state_key, state_value, detail FROM {STATE_TABLE} FINAL "
        f"WHERE startsWith(state_key, '{STATE_KEY_PREFIX}') AND state_value != '' "
        f"LIMIT {DISCOVERY_READ}"
    )
    return [
        CheckRow(
            str(r["org"]),
            str(r["namespace"]),
            str(r["state_key"]).removeprefix(STATE_KEY_PREFIX),
            _stored(r),
        )
        for r in rows
    ]


_TRANSCRIPT_COLUMNS = (
    "SELECT source_uri, title, JSONExtractString(metadata, 'ingested_from') AS uuid, "
    "JSONExtractString(metadata, 'source_meeting_id') AS meeting_id, "
    f"{ITEM_TIME_SQL} AS item_time {OWN_COPIES} "
)


def _transcripts(rows: Sequence[Mapping[str, Any]]) -> list[Transcript]:
    return [
        Transcript(
            str(r["source_uri"]),
            str(r.get("title") or ""),
            str(r.get("uuid") or ""),
            str(r.get("meeting_id") or ""),
            utc_instant(t) if isinstance(t := r.get("item_time"), datetime) else None,
        )
        for r in rows
    ]


async def transcripts_at(
    org: str,
    namespace: str,
    tag: str,
    uris: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[Transcript]:
    """The source's live copies at `uris`, in address order: one statement for each list
    of addresses a parameter carries."""
    client = ch or _default_client()
    out: list[Transcript] = []
    for part in ch_params.chunks(sorted(set(uris))):
        rows = await client.query_all(
            _TRANSCRIPT_COLUMNS + "AND source_uri IN {uris:Array(String)} "
            "ORDER BY source_uri LIMIT {limit:UInt32}",
            params=own_params(org, namespace, tag, uris=part, limit=len(part)),
        )
        out.extend(_transcripts(rows))
    return out


async def stored_transcripts(
    org: str,
    namespace: str,
    tag: str,
    *,
    after: str,
    recent_after: datetime | None,
    limit: int = PAGE,
    ch: _CHClient | None = None,
) -> list[Transcript]:
    """The source's live copies after the address `after`, in address order; with
    `recent_after`, only those whose item time is at or after it."""
    rows = await (ch or _default_client()).query_all(
        _TRANSCRIPT_COLUMNS + "AND source_uri > {after:String} "
        "AND ({recent_after:Nullable(DateTime64(3, 'UTC'))} IS NULL "
        f"OR {ITEM_TIME_SQL} >= {{recent_after:Nullable(DateTime64(3, 'UTC'))}}) "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params=own_params(
            org, namespace, tag, after=after, recent_after=recent_after, limit=max(0, int(limit))
        ),
    )
    return _transcripts(rows)
