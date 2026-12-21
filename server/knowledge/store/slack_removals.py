"""The one read of `loom.document_removals` a `slack` source's turn sends: the (channel,
UTC day) of its documents removed for retention, which the turn probes for new replies
(docs/architecture/document-sources.md, "A Slack source").

A record is kept until the purge worker deletes it 120 days after it finished, which
bounds what the probe reaches; nothing is written here."""

from __future__ import annotations

from datetime import date
from typing import Final

from server.core.repo_base import _CHClient, _default_client

# (channel, day) pairs one read answers; a source of 50 channels at the 120 days a record
# is kept holds 6,000.
DAYS_MAX: Final = 100_000  # not a setting: far past what one source holds

# A thread's day is its parent's (`slack://<team>/<channel>/<ts>`), a channel-day's its
# own (`slack://<team>/<channel>/day/<YYYY-MM-DD>`).
_DAYS: Final = (
    "SELECT channel, day FROM ("
    " SELECT splitByChar('/', source_uri) AS p, p[4] AS channel,"
    " if(p[5] = 'day', toDateOrNull(p[6]),"
    " toDate(toDateTime(toUInt32OrZero(splitByChar('.', p[5])[1]), 'UTC'))) AS day"
    " FROM loom.document_removals FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_name = {name:String}"
    " AND cause = 'retention' AND state IN ('removed', 'purged')"
    " AND item_type IN ('slack_thread', 'slack_channel_day')"
    " AND startsWith(source_uri, 'slack://'))"
    " WHERE day > toDate('1970-01-01')"
    " AND (channel, assumeNotNull(day)) > ({after_channel:String}, {after_day:Date})"
    " GROUP BY channel, day ORDER BY channel, day LIMIT {lim:UInt32}"
)


async def retention_removed_days(
    org: str,
    namespace: str,
    source_name: str,
    *,
    after: tuple[str, date],
    ch: _CHClient | None = None,
) -> list[tuple[str, date]]:
    """The (channel, UTC day) of the source's Slack documents removed for retention whose
    record is still kept, after `after` in (channel, day) order: one statement over the
    namespace's records."""
    rows = await (ch or _default_client()).query_all(
        _DAYS,
        {
            "org": org,
            "ns": namespace,
            "name": source_name,
            "after_channel": after[0],
            "after_day": after[1],
            "lim": DAYS_MAX,
        },
    )
    return [(str(r["channel"]), _day(r["day"])) for r in rows]


def _day(value: object) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value))


__all__ = ["DAYS_MAX", "retention_removed_days"]
