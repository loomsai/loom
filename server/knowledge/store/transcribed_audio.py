"""The audio seconds a namespace's transcriptions booked: the worker rows each finished call
writes to loom.agent_events, or loom.agent_events_private for a mirror."""

from __future__ import annotations

from datetime import datetime

from server.core.ch import decision_settings, sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client


async def seconds_today(
    org: str, namespace: str, *, operation: str, private: bool, ch: _CHClient | None = None
) -> tuple[float, datetime | None]:
    """The seconds `operation`'s rows booked for the namespace in the last 24 hours, and the
    oldest such row's time (naive UTC; None for none). A decision statement on the prefix
    `(org, namespace, agent, ts)` of the table's key: the worker books as agent '-'. Read
    sequentially consistent: a run hands its job on once its booking is in, after which
    only the booking counts it, so a later admit on any replica must see the booking."""
    ch = ch or _default_client()
    table = "loom.agent_events_private" if private else "loom.agent_events"
    with sequential_reads():
        rows = await ch.query_all(
            "SELECT count() AS n, sum(toFloat64OrZero(args['audio_seconds'])) AS used,"
            f" min(ts) AS oldest FROM {table}"
            " WHERE org = {org:String} AND namespace = {ns:String} AND agent = '-'"
            " AND ts >= now64(3) - INTERVAL 1 DAY"
            " AND operation = {op:String} AND kind = 'worker'",
            params={"org": org, "ns": namespace, "op": operation},
            settings=decision_settings(),
        )
    if not rows or not int(rows[0]["n"]):
        return 0.0, None
    return float(rows[0]["used"]), to_naive_utc(rows[0]["oldest"])
