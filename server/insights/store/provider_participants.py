"""Full-row process registrations, heartbeats and explicit transition acknowledgements."""

from datetime import datetime
from time import time_ns
from typing import Any
from uuid import UUID

from server.core.ch import sequential_reads
from server.core.ch_errors import error_code
from server.core.provider_process import (
    has_certificate,
    participant_proof,
    participant_tag,
    process_identity,
)
from server.core.repo_base import _CHClient, _default_client
from server.core.retirement import RetirementProof, get_gate
from server.settings import settings

TABLE = "loom._provider_participants"
# Heartbeat age is diagnostic; it never establishes permanent retirement.
STALE_AFTER_S = 60

# This conservative certificate subset never hides unknown retirement evidence.
# Bounded ASCII PIDs also exclude proofs the Python integer parser must refuse.
_CERTIFIED_RETIRED = (
    "state = 'retired' AND isValidUTF8(host_proof) "
    "AND length(splitByChar('|', host_proof)) = 9 "
    "AND arrayElement(splitByChar('|', host_proof), 9) = 'cell-retirement-v1' "
    "AND arrayAll(i -> notEmpty(arrayElement(splitByChar('|', host_proof), i)), [1,2,4,5,6]) "
    "AND length(arrayElement(splitByChar('|', host_proof), 5)) <= 20 "
    "AND match(arrayElement(splitByChar('|', host_proof), 5), '^[1-9][0-9]*$') "
    "AND match(arrayElement(splitByChar('|', host_proof), 6), '^[0-9]+$')"
)

# `expired` is decided on the server's clock, like the leases.
PARTICIPANTS_SQL = (
    "SELECT participant_id, transition_id, state, version, heartbeat_at, "
    "host_proof, "
    "heartbeat_at + toIntervalSecond(stale_after_s) < now64(3) AS expired "
    f"FROM {TABLE} FINAL WHERE NOT ({_CERTIFIED_RETIRED})"
)
ONE_SQL = (
    "SELECT state, version, "
    "heartbeat_at + toIntervalSecond(stale_after_s) < now64(3) AS expired "
    f"FROM {TABLE} FINAL WHERE participant_id = {{id:UUID}}"
)
OWN_VERSION_SQL = f"SELECT max(version) AS v FROM {TABLE} WHERE participant_id = {{id:UUID}}"
SEQUENTIAL = {"select_sequential_consistency": 1}
# The participants not retired whose last beat plus `window` reaches past `since` (a
# DateTime64(3) text on the server's clock) or past now, and with `since` those retired
# after it, judged on the server's clock. A retired row's `heartbeat_at` is its retirement,
# or for a death another process proved, the dead participant's last beat.
_RECENT_SQL = (
    "SELECT participant_id, host_proof, toString(heartbeat_at) AS last_beat, "
    "state != 'retired' AND heartbeat_at > now64(3) - toIntervalMillisecond({live:UInt32}) "
    f"AS live FROM {TABLE} FINAL "
    "WHERE (state != 'retired' OR {since:String} != '') "
    "AND if(state = 'retired', heartbeat_at, "
    "heartbeat_at + toIntervalMillisecond({window:UInt32})) "
    "> if({since:String} = '', now64(3), toDateTime64({since:String}, 3))"
)

# Queries still running for one participant, on every node of `ch_cluster`.
_RUNNING = (
    "SELECT count() AS running FROM {source} "
    "WHERE initial_query_id != currentQueryID() AND position(http_user_agent, {{tag:String}}) > 0"
)
RUNNING_LOCAL_SQL = _RUNNING.format(source="system.processes")
# Only inserts: what can still land a write of an older configuration. The
# participant's own heartbeat is not one.
_INSERTS = (
    " AND query_kind = 'Insert' "
    "AND NOT startsWith(Settings['log_comment'], 'provider.participant_heartbeat')"
)
# A server without the cluster answers for itself; any other failure is busy.
CLUSTER_DOESNT_EXIST = 701


# On chDB (`LOOM_STORAGE=chdb`) a statement carries no participant tag: the engine runs
# in this process and no other process can open its directory, so every statement but
# the engine's own refreshes of refreshable materialized views, which no participant
# sends, is this process's. An exclusion, so a renamed client counts more, never 0.
RUNNING_CHDB_SQL = (
    "SELECT count() AS running FROM system.processes "
    "WHERE initial_query_id != currentQueryID() "
    "AND client_name != 'refreshable materialized view'"
)


def _statements(identity: UUID | str, *, inserts: bool = False) -> tuple[list[str], dict[str, str]]:
    """The statements that count `identity`'s running queries, each tried when the one
    before names a missing cluster, and their parameters. On chDB another participant's
    are none: its engine stopped with its process."""
    if settings.storage == "chdb":
        if str(identity) != str(process_identity()):
            return [], {}
        return [RUNNING_CHDB_SQL + _INSERTS if inserts else RUNNING_CHDB_SQL], {}
    local = RUNNING_LOCAL_SQL + _INSERTS if inserts else RUNNING_LOCAL_SQL
    sqls = list(dict.fromkeys((running_sql(inserts=inserts), local)))
    return sqls, {"tag": participant_tag(identity)}


def running_sql(*, inserts: bool = False) -> str:
    cluster = settings.ch_cluster
    sql = (
        _RUNNING.format(source=f"clusterAllReplicas('{cluster}', system.processes)")
        if cluster
        else RUNNING_LOCAL_SQL
    )
    return sql + _INSERTS if inserts else sql


# Retired participants whose last row is older than this are deleted.
PRUNE_AFTER_H = 24
_PRUNE_IDS_SQL = (
    f"SELECT participant_id, state, version, host_proof FROM {TABLE} FINAL "
    f"WHERE {_CERTIFIED_RETIRED} "
    "AND heartbeat_at < now64(3) - toIntervalHour({hours:UInt32}) LIMIT 1000"
)
_PRUNE_SQL = f"ALTER TABLE {TABLE} DELETE WHERE participant_id IN {{ids:Array(UUID)}}"


async def participants(
    *, ch: _CHClient | None = None, host_proof: str | None = None
) -> list[dict[str, Any]]:
    with sequential_reads():
        if host_proof is None:
            rows = await (ch or _default_client()).query_all(PARTICIPANTS_SQL)
        else:
            rows = await (ch or _default_client()).query_all(
                PARTICIPANTS_SQL + " AND host_proof = {proof:String} LIMIT 2",
                {"proof": host_proof},
            )
    return [
        r
        for r in rows
        if r["state"] != "retired" or not has_certificate(str(r.get("host_proof") or ""))
    ]


async def recent(
    ch: _CHClient, *, window_s: float, live_s: float, since: str = ""
) -> list[dict[str, Any]]:
    """Each participant not retired whose last beat plus `window_s` reaches past `since`
    (a `DateTime64(3)` text on the server's clock), or past now without one, and with
    `since` each retired after it: its id, its `host_proof`, its last beat as text and
    whether it is not retired and that beat is younger than `live_s`."""
    with sequential_reads():
        rows = await ch.query_all(
            _RECENT_SQL,
            {"window": int(window_s * 1000), "live": int(live_s * 1000), "since": since},
        )
    return [dict(r) for r in rows]


async def record_participant(
    identity: UUID,
    transition: UUID,
    state: str,
    *,
    after: int = 0,
    version: int | None = None,
    ch: _CHClient | None = None,
) -> None:
    """`heartbeat_at` takes the server's clock (its column default); this process's
    own row carries its `host_proof`."""
    if state not in ("running", "drained"):
        raise ValueError("Unknown participant state")
    own = str(identity) == str(process_identity())
    if not own:
        raise ValueError("A process writes only its own running/drained registration")
    if get_gate().closed:
        raise ValueError("A permanently closed participant cannot re-enroll")
    await (ch or _default_client()).insert(
        TABLE,
        [
            {
                "participant_id": identity,
                "transition_id": transition,
                "state": state,
                "version": version if version is not None else max(time_ns(), after + 1),
                "stale_after_s": STALE_AFTER_S,
                "host_proof": participant_proof(),
            }
        ],
    )


async def record_retirement(
    proof: RetirementProof, *, ch: _CHClient | None = None, last_beat: datetime | None = None
) -> None:
    """The sole retired-row writer, passed evidence from the guarded lifecycle. A death
    another process proved passes the dead participant's `last_beat`, which the row keeps as
    its `heartbeat_at`, so the row of a participant long dead does not read as one that ran
    until now; a process retiring itself takes the server's clock."""
    if not isinstance(proof, RetirementProof) or not has_certificate(proof.host_proof):
        raise ValueError("Retirement requires verified process evidence")
    row: dict[str, Any] = {
        "participant_id": proof.participant,
        "transition_id": UUID(int=0),
        "state": "retired",
        "version": max(time_ns(), proof.after + 1, proof.version or 0),
        "stale_after_s": 0,
        "host_proof": proof.host_proof,
    }
    if last_beat is not None:
        row["heartbeat_at"] = last_beat
    if not proof.evidence:
        # Every other retirement writes the row it always wrote, so a schema without
        # migration 218 still takes it.
        await (ch or _default_client()).insert(TABLE, [row])
        return
    # The census is the whole proof of this retirement: never insert the row without it.
    await (ch or _default_client()).insert(
        TABLE, [{**row, "exit_evidence": proof.evidence}], required_columns={"exit_evidence"}
    )


async def prune_retired(*, ch: _CHClient | None = None) -> int:
    """Age selects already certified permanent retirements, never unknown rows.

    Retired UUIDs cannot re-enroll. An earlier in-flight beat is below the final
    version; removing every version cannot resurrect that beat.
    """
    client = ch or _default_client()
    with sequential_reads():
        rows = await client.query_all(_PRUNE_IDS_SQL, {"hours": PRUNE_AFTER_H})
        ids = [r["participant_id"] for r in rows if has_certificate(str(r.get("host_proof") or ""))]
        if not ids:
            return 0
        latest = await client.query_all(
            f"SELECT participant_id, state, version, host_proof FROM {TABLE} FINAL "
            "WHERE participant_id IN {ids:Array(UUID)}",
            {"ids": ids},
        )
        expected = {str(r["participant_id"]): int(r["version"]) for r in rows}
        ids = [
            r["participant_id"]
            for r in latest
            if r["state"] == "retired"
            and int(r["version"]) == expected.get(str(r["participant_id"]))
            and has_certificate(str(r.get("host_proof") or ""))
        ]
        if ids:
            await client.execute(_PRUNE_SQL, {"ids": ids})
    return len(ids)


async def running_queries(
    identity: UUID | str, *, ch: _CHClient | None = None, inserts: bool = False
) -> int | None:
    """None when the count is unknown: the caller treats that as busy. `inserts`
    counts only its running inserts."""
    client = ch or _default_client()
    sqls, params = _statements(identity, inserts=inserts)
    if not sqls:
        return 0
    for sql in sqls:
        try:
            row = await client.query_one(sql, params)
        except Exception as e:  # noqa: BLE001 — only a missing cluster asks the local server
            if error_code(e) == CLUSTER_DOESNT_EXIST:
                continue
            return None
        return int(row["running"]) if row is not None and type(row.get("running")) is int else None
    return None
