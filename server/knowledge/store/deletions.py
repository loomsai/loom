"""The audit rows that say how a document left a namespace: the move or, without one, the
newest delete or bulk delete of each address, and a source's retirement rows, which name
no address. Read by the decision cascade's cause inference and by `knowledge.list
deleted_only` (docs/architecture/decision-lineage.md); `knowledge.restore` reads only the
move's own row of one address (`moved_to`).

Each read is on `loom.audit_log`'s `(org, namespace, event_type, ts)` prefix from a
lower time bound; a move's own row, written where the documents went, is found by the
namespace it names in `from_namespace`. A move's own row counts from `MOVE_ROW_SLACK`
before an address's tombstone until `MOVE_ROW_MAX` after it, a delete row from
`RETIREMENT_MATCH` before it on: an earlier row is of an earlier deletion a restore undid.
A move's own row names only the documents that moved and is written right after each
one's tombstone, so within its window it outranks any delete row, which a later call that
found the document already gone also writes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from server.core import ch_params
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.deleted_reasons import RETIREMENT_MATCH

# not a setting: a page spanning more retirement rows of its sources loses the rest
RETIREMENTS_MAX: Final = 10_000
# not a setting: how far before its tombstone a move's own row may read, written by the
# same process right after it: the two clocks' rounding
MOVE_ROW_SLACK: Final = timedelta(seconds=1)
# not a setting: how long after its tombstone a move's own row still counts, written
# under the same claims right after it: a later row may follow a move back and a delete
MOVE_ROW_MAX: Final = timedelta(seconds=60)

_REMOVAL_EVENTS: Final = """SELECT src AS source_uri,
       argMax(kind, rank) AS event_type, argMax(actor, rank) AS actor, argMax(at, rank) AS ts,
       argMax(dest, rank) AS moved_to
FROM (
    SELECT ts AS at, actor, event_type AS kind, if(namespace = {ns:String}, '', namespace) AS dest,
           arrayJoin(if(JSONHas(subject, 'source_uris'),
                        JSONExtract(subject, 'source_uris', 'Array(String)'),
                        [JSONExtractString(subject, 'source_uri')])) AS src,
           -- ms from the address's tombstone to the row
           toUnixTimestamp64Milli(ts)
               - {deleted_ms:Array(Int64)}[indexOf({uris:Array(String)}, src)] AS lag,
           -- a move first, then the newest
           (kind = 'knowledge.move', at) AS rank
    FROM loom.audit_log
    WHERE org = {org:String} AND ts >= {since:DateTime64(3)}
      -- a delete's row is written where the document was; a move's own row where the
      -- documents went, naming where they came from and only the documents that moved
      -- (the row the transport writes here names every document the call asked for)
      AND ((namespace = {ns:String}
            AND event_type IN ('knowledge.delete', 'knowledge.bulk_delete'))
           OR (event_type = 'knowledge.move'
               AND JSONExtractString(subject, 'from_namespace') = {ns:String}))
)
WHERE src IN {uris:Array(String)}
  -- a move's own row from MOVE_ROW_SLACK before its tombstone, which the same process
  -- wrote just before it, until MOVE_ROW_MAX after; a delete's from RETIREMENT_MATCH before it
  AND if(kind = 'knowledge.move',
         lag BETWEEN -{move_slack_ms:Int64} AND {move_max_ms:Int64},
         lag >= -{match_ms:Int64})
GROUP BY src
LIMIT {lim:UInt32}"""


async def removal_events(
    org: str,
    namespace: str,
    deleted_at: Mapping[str, datetime],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The `knowledge.move` row, else the newest `knowledge.delete` or
    `knowledge.bulk_delete` row, of each address that counts for its tombstone at
    `deleted_at[address]`, with its actor and time, and for a move the namespace it went
    to (`moved_to`, '' for a delete): one row per address that has one."""
    if not deleted_at:
        return []
    at = {u: as_aware_utc(t) for u, t in deleted_at.items()}
    ms = {u: int(t.timestamp() * 1000) for u, t in at.items()}
    match_ms = int(RETIREMENT_MATCH.total_seconds() * 1000)
    move_slack_ms = int(MOVE_ROW_SLACK.total_seconds() * 1000)
    move_max_ms = int(MOVE_ROW_MAX.total_seconds() * 1000)
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks_multi(
        sorted(ms), widths=lambda u: (ch_params.rendered_width(u), ch_params.rendered_width(ms[u]))
    ):
        out += await (ch or _default_client()).query_all(
            _REMOVAL_EVENTS,
            {
                "org": org,
                "ns": namespace,
                "since": min(at[u] for u in part) - RETIREMENT_MATCH,
                "uris": part,
                "deleted_ms": [ms[u] for u in part],
                "match_ms": match_ms,
                "move_slack_ms": move_slack_ms,
                "move_max_ms": move_max_ms,
                "lim": len(part),
            },
        )
    return out


_MOVED_TO: Final = """SELECT namespace
FROM loom.audit_log
WHERE org = {org:String} AND event_type = 'knowledge.move'
  AND ts BETWEEN {since:DateTime64(3)} AND {until:DateTime64(3)}
  AND JSONExtractString(subject, 'from_namespace') = {ns:String}
  AND has(JSONExtract(subject, 'source_uris', 'Array(String)'), {uri:String})
ORDER BY ts DESC
LIMIT 1"""


async def moved_to(
    org: str,
    namespace: str,
    source_uri: str,
    deleted_at: datetime,
    *,
    ch: _CHClient | None = None,
) -> str | None:
    """Where a move took the address whose tombstone is at `deleted_at`: the namespace its
    own row was written in, None when no move row counts for that tombstone. The answer
    `removal_events` gives, since a move row that counts outranks every delete row, read
    from only the minute such a row counts in, so the org's other months are not read."""
    at = as_aware_utc(deleted_at)
    rows = await (ch or _default_client()).query_all(
        _MOVED_TO,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "since": at - MOVE_ROW_SLACK,
            "until": at + MOVE_ROW_MAX,
        },
    )
    return str(rows[0]["namespace"]) if rows else None


async def retirements(
    org: str,
    namespace: str,
    names: Sequence[str],
    *,
    since: datetime,
    until: datetime,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The `knowledge.delete` rows a retirement of the named sources wrote between `since`
    and `until`, oldest first: each names the source, the reason and the actor, never an
    address."""
    if not names:
        return []
    return await (ch or _default_client()).query_all(
        """SELECT JSONExtractString(subject, 'source_name') AS source_name,
               JSONExtractString(subject, 'reason') AS reason, actor, ts
        FROM loom.audit_log
        WHERE org = {org:String} AND namespace = {ns:String} AND event_type = 'knowledge.delete'
          AND ts >= {since:DateTime64(3)} AND ts <= {until:DateTime64(3)}
          AND JSONExtractString(subject, 'reason') != ''
          AND JSONExtractString(subject, 'source_name') IN {names:Array(String)}
        ORDER BY ts
        LIMIT {lim:UInt32}""",
        {
            "org": org,
            "ns": namespace,
            "since": since,
            "until": until,
            "names": sorted(set(names)),
            "lim": RETIREMENTS_MAX,
        },
    )


__all__ = ["RETIREMENTS_MAX", "moved_to", "removal_events", "retirements"]
