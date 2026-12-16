"""loom.session_outcomes_by_user: one outcome label per session, written by the
distiller's judge and by a client's `run.complete`, and the `loom.agent_runs` read
that gives the judge a session's goal and final response."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client

# Outcomes keyed by (org, namespace, agent, user_id, session_id).
OUTCOMES_TABLE = "loom.session_outcomes_by_user"

# A session summary's identity and the run it records ("-" for none):
# (org, namespace, agent, user_id, session_id, run_id).
RunIdentity = tuple[str, str, str, str, str, str]
_IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "run_id")

# `pending`: still active and begun within the wait, so its ending may still come.
_RECORDED_RUNS_SQL = """
    SELECT org, namespace, agent, user_id, session_id, run_id, goal, final_response,
           status = 'active' AND started_at > now64(3) - INTERVAL {wait:UInt32} HOUR AS pending
    FROM loom.agent_runs FINAL
    WHERE (org, namespace, agent, user_id, session_id, run_id)
          IN {keys:Array(Tuple(String, String, String, String, String, String))}
"""

_NEWEST_RUNS_SQL = """
    SELECT org, namespace, agent, user_id, session_id, run_id, goal, final_response,
           status = 'active' AND started_at > now64(3) - INTERVAL {wait:UInt32} HOUR AS pending
    FROM loom.agent_runs FINAL
    WHERE (org, namespace, agent, user_id, session_id)
          IN {keys:Array(Tuple(String, String, String, String, String))}
    ORDER BY started_at DESC, run_id
    LIMIT 1 BY org, namespace, agent, user_id, session_id
"""


async def insert_outcomes(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Commit outcome rows (built by `build_outcome_row`) before returning: the
    contrast pass and procedure readouts read them back."""
    await (ch or _default_client()).insert(
        OUTCOMES_TABLE, rows, settings={"async_insert": 0, "wait_for_async_insert": 1}
    )


def _identity(run: dict[str, Any]) -> RunIdentity:
    org, ns, agent, user, session, run_id = (str(run.get(c) or "") for c in _IDENTITY)
    return org, ns, agent, user, session, run_id


async def session_runs(
    identities: Sequence[RunIdentity], *, wait_hours: int, ch: _CHClient | None = None
) -> dict[RunIdentity, dict[str, Any]]:
    """The run each summary identity names, keyed by that identity: the recorded run
    when it carries the same agent, user and session, else, for "-", the newest run
    under that agent, user and session. A run of another identity never matches.
    `pending` is set on a run still active less than `wait_hours` after it began."""
    recorded = sorted({i for i in identities if i[5] != "-"})
    unrecorded = sorted({i[:5] for i in identities if i[5] == "-"})
    ch = ch or _default_client()
    out: dict[RunIdentity, dict[str, Any]] = {}
    for ids in chunks(recorded):
        for run in await ch.query_all(_RECORDED_RUNS_SQL, params={"keys": ids, "wait": wait_hours}):
            out[_identity(run)] = run
    for sessions in chunks(unrecorded):
        for run in await ch.query_all(
            _NEWEST_RUNS_SQL, params={"keys": sessions, "wait": wait_hours}
        ):
            out[(*_identity(run)[:5], "-")] = run
    return out
