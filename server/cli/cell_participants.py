"""The processes that write this cell's ClickHouse, as `loom cell prepare`, `attach` and
`restore` count them beside the heartbeats (docs/architecture/cells.md, "Processes on
another Postgres").

Every server process and workers child, and the `loom` commands (each one connected
through `run_connected`, and the others that open a participant), register in
`loom._provider_participants` before their first write and beat there until they retire,
whatever Postgres they use. Under the Postgres authority the cell row of a server process
and of a workers child carries its participant id (`instances.cell_row`). A participant
that no recent cell row of the cell's Postgres carries writes this ClickHouse unseen by the
heartbeats.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import instances
from server.core.provider_process import process_identity
from server.insights.app.provider_barrier import HEARTBEAT_S, SHUTDOWN_RETIRE_S
from server.insights.store import provider_participants
from server.settings import settings

# What a participant no cell row of the cell's Postgres carries can be, for the refusals:
# CAUSES for a live one, STOPPED_CAUSES for one that stopped beating.
_CAUSES = (
    "a process beating into another Postgres, one under the ClickHouse authority, one "
    "{booting}, or a `loom` command run on this ClickHouse"
)
CAUSES = _CAUSES.format(booting="still booting")
STOPPED_CAUSES = _CAUSES.format(booting="that stopped while booting")


@dataclass(frozen=True)
class Since:
    """One moment on each store's clock: Postgres stamps the instance and cell rows,
    ClickHouse the participants (a `DateTime64(3)` text)."""

    postgres: datetime
    clickhouse: str


@dataclass(frozen=True)
class Participant:
    """A participant: its last beat (ClickHouse's text; for a retired one, its retirement
    or, when another process proved its death, its last beat), whether it is not retired and
    that beat is inside the live window, and whether a cell row of the cell's Postgres
    carries it."""

    participant_id: str
    host: str
    last_beat: str
    live: bool
    accounted: bool = False

    def __str__(self) -> str:
        return f"participant {self.participant_id} on {self.host}"


def names(found: Iterable[Participant]) -> str:
    return ", ".join(str(p) for p in list(found)[:5])


def _window(window_s: float) -> float:
    # A participant beats every HEARTBEAT_S whatever LOOM_INSTANCE_HEARTBEAT_SECONDS says,
    # so a window never spans fewer than three of its beats.
    return max(window_s, 3 * HEARTBEAT_S)


def _carried_window(window_s: float) -> float:
    """How long a cell row carries its participant: the participant's window plus how far
    the process's last cell beat can trail its last participant beat. The cell row beats
    every LOOM_INSTANCE_HEARTBEAT_SECONDS until the stop beat, which writes none, and the
    participant until it retires, after the shutdown's drains: one interval after a crash,
    the drains and the retirement more after a stop."""
    tail = instances.SHUTDOWN_DRAIN_BUDGET_S + SHUTDOWN_RETIRE_S
    return _window(window_s) + float(settings.instance_heartbeat_seconds) + tail


async def writing(ch: Any, *, window_s: float, since: str = "") -> list[Participant]:
    """Each participant not retired whose last beat plus `window_s` reaches past `since`
    (ClickHouse's text) or past now, and with `since` each retired after it, judged on
    ClickHouse's clock, but this process's own: a command connected through `run_connected`
    registers as one."""
    rows = await provider_participants.recent(
        ch, window_s=_window(window_s), live_s=_window(instances.live_window_s()), since=since
    )
    me = str(process_identity())
    return [
        Participant(
            participant_id=str(r["participant_id"]),
            host=str(r["host_proof"]).split("|")[0] or "an unknown host",
            last_beat=str(r["last_beat"]),
            live=bool(r["live"]),
        )
        for r in rows
        if str(r["participant_id"]) != me
    ]


async def counted(
    ch: Any, conn: Any = None, *, window_s: float, since: Since | None = None
) -> list[Participant]:
    """`writing`, each marked `accounted` when a cell row of the cell's Postgres carries it
    (read on `conn`, or else the pool) and that row's last beat is inside the carried window
    (`_carried_window`)."""
    found = await writing(ch, window_s=window_s, since="" if since is None else since.clickhouse)
    if not found:
        return []
    carried = await instances.read_carried_participants(
        window_s=_carried_window(window_s),
        since=None if since is None else since.postgres,
        conn=conn,
    )
    return [dataclasses.replace(p, accounted=p.participant_id in carried) for p in found]


async def unaccounted(ch: Any, conn: Any, *, window_s: float) -> list[Participant]:
    """The participants beating inside `window_s` that no cell row of the cell's Postgres
    carries."""
    return [p for p in await counted(ch, conn, window_s=window_s) if not p.accounted]
