"""Every statement of decision.review_queue: the narrow key page of the discussion decisions
that wait for a person (S-Q1) and of the decisions whose mark stands (S-Q2). One row per
decision, with the counts over every page in the same statement; the handler reads the
page's wide columns by key afterwards (server/memory/app/review_queue.py).

S-Q1 names `decision_sources` three times: twice in the narrow CTE `n` (three key columns,
no FINAL), which only restricts the reads of `loom.memory` and `loom.discussion_turns` to
its keys and documents, and once in `e` (FINAL, one live edge per key), which ClickHouse
evaluates again at each reference and so is referenced once.

No statement aliases anything `AS memory_id`: the alias would shadow the UUID column in
WHERE, ORDER BY and LIMIT BY. The id is served as `mid`.

S-Q1 ignores `loom.memory`'s `memory_key_ngram` index: `m` reads its rows by key prefix,
which the index never narrows, while checking each key of `n` against each granule's
ngram filter cost seconds for tens of thousands of keys.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store.sql import attested_sql

# The extractor's decisions of one namespace: a prefix of both tables' sort keys.
_PREFIX: Final = (
    "org = {org:String} AND namespace = {ns:String}"
    f" AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-' AND session_id = '-'"
)
# A live edge of a listed origin inside the window; an edge with no item time is judged by
# its row's time in `k`. A live edge carrying a privacy cause marks a decision the next
# cascade pass purges: never offered for review.
_LIVE_EDGES: Final = (
    f"{_PREFIX} AND state = 'live' AND cause NOT IN {{privacy:Array(String)}}"
    " AND origin IN {origins:Array(String)}"
    " AND ({all:UInt8} OR item_time IS NULL OR item_time >= {since:DateTime64(3, 'UTC')})"
)
_URI: Final = " AND source_uri = {source_uri:String}"
_KEY: Final = " AND memory_key = {memory_key:String}"
_SOURCE: Final = " AND e.doc_namespace = {ns:String} AND e.source_name = {source:String}"
_EVIDENCE: Final = (
    " AND m.mid IN (SELECT toString(memory_id) FROM loom.decision_reviews"
    " WHERE org = {org:String} AND namespace = {ns:String} AND action = 'needs_evidence')"
)
_AFTER: Final = (
    " AND (item_time < {ct:DateTime64(3, 'UTC')}"
    " OR (item_time = {ct:DateTime64(3, 'UTC')} AND memory_key > {ck:String}))"
)
# `m` is a primary-key read: the ngram filter skips nothing and costs a check per key.
_SETTINGS: Final = "SETTINGS ignore_data_skipping_indices = 'memory_key_ngram'"
_MARKED_AFTER: Final = (
    " AND (marked_at < {ct:DateTime64(3, 'UTC')}"
    " OR (marked_at = {ct:DateTime64(3, 'UTC')} AND mid > {ck:String}))"
)


@dataclass(frozen=True, slots=True)
class QueueFilters:
    """What S-Q1 selects. `since` None lists every date; `needs_evidence` keeps only the
    decisions with a steward's request on record (a superset: the handler folds them)."""

    origins: tuple[str, ...]
    since: datetime | None
    source: str = ""
    source_uri: str = ""
    memory_key: str = ""
    has_check_flags: bool | None = None
    needs_evidence: bool = False
    participant_mine: bool = False


class QueueKey(NamedTuple):
    """One decision of a page: its key, row id, the live edge the page names, and the time
    it is ordered by (the item's, else the row's)."""

    memory_key: str
    memory_id: str
    doc_namespace: str
    source_uri: str
    origin: str
    item_time: datetime
    has_flags: bool
    caller_item: bool  # the item's recorded emails include one of the caller's


class KeyPage(NamedTuple):
    rows: list[QueueKey]  # at most limit + 1
    total: int
    participant_items: int


class MarkedKey(NamedTuple):
    memory_id: str
    marked_at: datetime  # its newest reject record's time


class MarkedPage(NamedTuple):
    rows: list[MarkedKey]  # at most limit + 1
    total: int


def queue_keys_sql(f: QueueFilters, *, after: bool) -> str:
    """S-Q1 for `f`, with the cursor condition when `after`."""
    narrow = (_URI if f.source_uri else "") + (_KEY if f.memory_key else "")
    flags = {None: "", True: " AND e.has_flags", False: " AND NOT e.has_flags"}
    wide = (
        (_SOURCE if f.source else "")
        + flags[f.has_check_flags]
        + (_EVIDENCE if f.needs_evidence else "")
        + (" AND caller_item" if f.participant_mine else "")
    )
    return f"""WITH n AS (
    SELECT memory_key, doc_namespace, source_uri
    FROM loom.decision_sources
    WHERE {_LIVE_EDGES}{narrow}
),
e AS (
    SELECT memory_key, doc_namespace, source_uri, source_name, origin, item_time,
           check_flags != '[]' AS has_flags
    FROM loom.decision_sources FINAL
    WHERE {_LIVE_EDGES}{narrow}
    ORDER BY memory_key, item_time DESC NULLS LAST, doc_namespace, source_uri
    LIMIT 1 BY memory_key
),
m AS (
    SELECT memory_key, toString(memory_id) AS mid,
           toDateTime64(ifNull(valid_at, created_at), 3, 'UTC') AS row_time
    FROM loom.memory FINAL
    WHERE {_PREFIX}
      AND memory_key IN (SELECT memory_key FROM n){_KEY if f.memory_key else ""}
      AND memory_type = 'decision' AND tombstoned_at IS NULL AND status = 'active'
      AND NOT (startsWith(verified_by, 'human:') AND {attested_sql()})
),
mine AS (
    SELECT DISTINCT namespace, source_uri
    FROM loom.discussion_turns FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND source_uri IN (SELECT source_uri FROM n WHERE doc_namespace = {{ns:String}})
      AND hasAny(participant_emails, {{aliases:Array(String)}})
),
k AS (
    SELECT e.memory_key AS memory_key, m.mid AS mid, e.doc_namespace AS doc_namespace,
           e.source_uri AS source_uri, e.origin AS origin,
           ifNull(e.item_time, m.row_time) AS item_time, e.has_flags AS has_flags,
           (e.doc_namespace, e.source_uri) IN (SELECT namespace, source_uri FROM mine)
               AS caller_item
    FROM e INNER JOIN m ON m.memory_key = e.memory_key
    WHERE ({{all:UInt8}} OR ifNull(e.item_time, m.row_time) >= {{since:DateTime64(3, 'UTC')}}){wide}
)
SELECT memory_key, mid, doc_namespace, source_uri, origin, item_time, has_flags, caller_item,
       count() OVER () AS total, countIf(caller_item) OVER () AS participant_items
FROM k
QUALIFY 1{_AFTER if after else ""}
ORDER BY item_time DESC, memory_key ASC
LIMIT {{limit_plus_one:UInt32}}
{_SETTINGS}"""


def queue_keys_params(
    org: str,
    namespace: str,
    f: QueueFilters,
    *,
    aliases: tuple[str, ...],
    after: tuple[datetime, str] | None,
    limit: int,
) -> dict[str, Any]:
    """S-Q1's parameters. With no aliases `[""]`, which no recorded email equals."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "privacy": list(PRIVACY_CAUSES),
        "origins": list(f.origins),
        "all": 1 if f.since is None else 0,
        "since": f.since or datetime(1970, 1, 1),
        "aliases": list(aliases) or [""],
        "limit_plus_one": limit + 1,
    }
    if f.source_uri:
        params["source_uri"] = f.source_uri
    if f.memory_key:
        params["memory_key"] = f.memory_key
    if f.source:
        params["source"] = f.source
    if after is not None:
        params["ct"], params["ck"] = after
    return params


async def queue_keys(
    org: str,
    namespace: str,
    f: QueueFilters,
    *,
    aliases: tuple[str, ...],
    after: tuple[datetime, str] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> KeyPage:
    """One page of S-Q1, newest item first, after the `(item_time, memory_key)` position
    `after`; the counts cover every page. A page with no row counts nothing: rerun with
    no cursor and `limit` 0 for the counts alone."""
    rows = await (ch or _default_client()).query_all(
        queue_keys_sql(f, after=after is not None),
        queue_keys_params(org, namespace, f, aliases=aliases, after=after, limit=limit),
    )
    keys = [
        QueueKey(
            memory_key=str(r["memory_key"]),
            memory_id=str(r["mid"]),
            doc_namespace=str(r["doc_namespace"]),
            source_uri=str(r["source_uri"]),
            origin=str(r["origin"]),
            item_time=r["item_time"],
            has_flags=bool(r["has_flags"]),
            caller_item=bool(r["caller_item"]),
        )
        for r in rows
    ]
    first = rows[0] if rows else {}
    return KeyPage(keys, int(first.get("total") or 0), int(first.get("participant_items") or 0))


def marked_keys_sql(*, memory_key: bool, after: bool) -> str:
    """S-Q2: the decisions of the namespace with a reject record, newest mark first. A
    superset: a withdrawn mark is dropped by the handler."""
    key = _KEY if memory_key else ""
    return f"""SELECT toString(memory_id) AS mid, max(at) AS marked_at,
       count() OVER () AS total
FROM loom.decision_reviews
WHERE org = {{org:String}} AND namespace = {{ns:String}} AND action = 'reject'{key}
GROUP BY memory_id
QUALIFY 1{_MARKED_AFTER if after else ""}
ORDER BY marked_at DESC, mid ASC
LIMIT {{limit_plus_one:UInt32}}"""


async def marked_keys(
    org: str,
    namespace: str,
    *,
    memory_key: str,
    after: tuple[datetime, str] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> MarkedPage:
    """One page of S-Q2 after the `(marked_at, mid)` position `after`; `total` covers
    every page, and a page with no row counts nothing."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit_plus_one": limit + 1}
    if memory_key:
        params["memory_key"] = memory_key
    if after is not None:
        params["ct"], params["ck"] = after
    rows = await (ch or _default_client()).query_all(
        marked_keys_sql(memory_key=bool(memory_key), after=after is not None), params
    )
    marked = [MarkedKey(str(r["mid"]), r["marked_at"]) for r in rows]
    return MarkedPage(marked, int(rows[0]["total"]) if rows else 0)


__all__ = [
    "KeyPage",
    "MarkedKey",
    "MarkedPage",
    "QueueFilters",
    "QueueKey",
    "marked_keys",
    "marked_keys_sql",
    "queue_keys",
    "queue_keys_params",
    "queue_keys_sql",
]
