"""The fetches of a namespace's skills, read from the request ledger.

One statement over the masked ledger rows (`MASKED_EVENTS`): the answered `skill.get`
calls of one namespace in a window whose answer carried one of the hashes given, each
from the time given for its hash. The rows are grouped so one report costs a bounded
answer however many fetches the window holds: a group is one hash, session, principal,
consumer and transport. No column holds skill text: the ledger keeps the hash a read
answered, never the text.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.observability.store.event_reads import MASKED_EVENTS

# The scope leads with the ledger's key prefix `(org, namespace)` and bounds `ts`, which
# the table is partitioned by. A worker's row is no request. A marked row (a request
# that served a private source) is masked to `success = false` with no `args`; a
# `skill.get` row is never one.
FETCHES = (
    "SELECT content_sha256, session_id, subject, consumer, transport, "
    "count() AS fetches, min(ts) AS first_at, max(ts) AS last_at "
    "FROM (SELECT ts, session_id, subject, consumer, transport, "
    "args['out_content_sha256'] AS content_sha256 "
    f"FROM {MASKED_EVENTS} "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND ts >= {since:DateTime64(3)} "
    "AND operation = 'skill.get' AND kind != 'worker' AND success) "
    "WHERE has({hashes:Array(String)}, content_sha256) "
    "AND ts >= arrayElement({published:Array(DateTime)}, "
    "indexOf({hashes:Array(String)}, content_sha256)) "
    "GROUP BY content_sha256, session_id, subject, consumer, transport "
    "ORDER BY last_at DESC, content_sha256, session_id, subject, consumer, transport "
    "LIMIT {limit:UInt32}"
)


async def fetch_groups(
    org: str,
    namespace: str,
    since: datetime,
    published: Mapping[str, datetime],
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The fetches of `namespace` since `since`, grouped, the group read last first, at
    most `limit` groups. `published` maps each hash that counts to the time a read of
    it counts from; a read of any other hash, and an earlier read, is no fetch. With no
    hash there is nothing to read. A failed read raises: it is never answered as no
    fetch."""
    if not published:
        return []
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        FETCHES,
        params={
            "org": org,
            "ns": namespace,
            "since": since,
            "hashes": list(published),
            "published": list(published.values()),
            "limit": limit,
        },
    )
    return rows
