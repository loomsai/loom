"""A chat source's archive import jobs and the decisions people made on them
(`loom.knowledge_source_archive_imports`, docs/architecture/document-sources.md#archive-import).

Each row key has one writer: the import op writes a job's first row and its decision
rows, the sync worker every later job row. Each insert takes a version past its own key's
newest row, so a user erasure's rewrite of a decision is never outranked by a writer whose
clock runs ahead. The reads that build a `JobView` decide (the caps, the one open job of a
source, a confirm), so they read sequentially consistent with the condition cache off; none
returns a job's 'index' row, which only the sync worker reads, by its full key.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Final

from server.core.ch import decision_settings, sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.knowledge.domain.archive_jobs import (
    DECISION_KINDS,
    HOLDING,
    JOB_STALL,
    JOB_STATES,
    KNOWN,
    SOURCE_REMOVED,
    DecisionRow,
    JobRow,
    JobView,
)
from server.knowledge.domain.source_controls import utc_instant
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.domain.trust import fold_principal

TABLE: Final = "loom.knowledge_source_archive_imports"
_COLUMNS = (
    "source_name, toString(source_id) AS source_id, job_id, row_kind, state, error, "
    "paused_reason, arrayMap(u -> toString(u), upload_ids) AS upload_ids, part_sha256, "
    "archive_bytes, channels, since, until, team_id, preview, preview_sha256, expires_at, "
    "counts, checkpoint, decided_by, decided_sha256, reason, started_at, ended_at, "
    "created_at, changed_at"
)
_SOURCE = "org = {org:String} AND namespace = {ns:String} AND source_name = {src:String}"
# Every read that builds a JobView leaves the 'index' row out: it can hold megabytes. Its
# PREWHERE names sort key columns only, which every version of a row shares, so it is exact
# before the merge, and FINAL never merges an index row.
_VIEW_ROWS = "row_kind != 'index'"
_STALL_S: Final = int(JOB_STALL.total_seconds())


def _identity(org: str, namespace: str, source_name: str, source_id: str) -> dict[str, Any]:
    # A source's rows are no person's: the subjects live in `decided_by`.
    return {
        "org": org,
        "namespace": namespace,
        "source_name": source_name,
        "source_id": source_id,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
    }


def job_row(row: JobRow, *, version: int) -> dict[str, Any]:
    """Every column of a job row (FINAL serves a key's newest row whole)."""
    return {
        **_identity(row.org, row.namespace, row.source_name, row.source_id),
        "job_id": row.job_id,
        "row_kind": "job",
        "state": row.state,
        "error": row.error,
        "paused_reason": row.paused_reason,
        "upload_ids": list(row.upload_ids),
        "part_sha256": list(row.part_sha256),
        "archive_bytes": row.archive_bytes,
        "channels": list(row.channels),
        "since": row.since,
        "until": row.until,
        "team_id": row.team_id,
        "preview": row.preview,
        "preview_sha256": row.preview_sha256,
        "expires_at": row.expires_at,
        "counts": row.counts,
        "checkpoint": row.checkpoint,
        "decided_by": "",
        "decided_sha256": "",
        "reason": "",
        "started_at": row.started_at,
        "ended_at": row.ended_at,
        "created_at": row.created_at,
        "changed_at": row.changed_at,
        "version": version,
    }


def decision_row(row: DecisionRow, *, version: int) -> dict[str, Any]:
    """Every column of a decision row. `decided_by` is stored case-folded, as a user
    erasure spells the user's principals (`predicates.label_actors`)."""
    return {
        **_identity(row.org, row.namespace, row.source_name, row.source_id),
        "job_id": row.job_id,
        "row_kind": row.row_kind,
        "state": "",
        "error": "",
        "paused_reason": "",
        "upload_ids": [],
        "part_sha256": [],
        "archive_bytes": 0,
        "channels": [],
        "since": None,
        "until": None,
        "team_id": "",
        "preview": row.preview,
        "preview_sha256": row.preview_sha256,
        "expires_at": row.expires_at,
        "counts": "{}",
        "checkpoint": "{}",
        "decided_by": fold_principal(row.decided_by),
        "decided_sha256": row.decided_sha256,
        "reason": row.reason,
        "started_at": None,
        "ended_at": None,
        "created_at": row.created_at,
        "changed_at": row.created_at,
        "version": version,
    }


async def _version(row: JobRow | DecisionRow, row_kind: str, client: _CHClient) -> int:
    """A version past the newest row of the row's own key."""
    key = {
        "org": row.org,
        "namespace": row.namespace,
        "source_name": row.source_name,
        "job_id": row.job_id,
        "row_kind": row_kind,
    }
    return await next_version(client, TABLE, key)


async def insert_job(row: JobRow, *, ch: _CHClient | None = None) -> None:
    client = ch or _default_client()
    stored = job_row(row, version=await _version(row, "job", client))
    await client.insert(TABLE, [stored], settings={"async_insert": 0})


async def insert_decision(row: DecisionRow, *, ch: _CHClient | None = None) -> None:
    client = ch or _default_client()
    stored = decision_row(row, version=await _version(row, row.row_kind, client))
    await client.insert(TABLE, [stored], settings={"async_insert": 0})


def _when(value: Any) -> datetime | None:
    return utc_instant(value) if isinstance(value, datetime) else None


def _job_of(org: str, namespace: str, r: Mapping[str, Any]) -> JobRow:
    return JobRow(
        org=org,
        namespace=namespace,
        source_name=str(r["source_name"]),
        source_id=str(r["source_id"]),
        job_id=str(r["job_id"]),
        state=str(r["state"]),
        created_at=utc_instant(r["created_at"]),
        changed_at=utc_instant(r["changed_at"]),
        error=str(r["error"]),
        paused_reason=str(r["paused_reason"]),
        upload_ids=tuple(str(u) for u in r["upload_ids"]),
        part_sha256=tuple(str(s) for s in r["part_sha256"]),
        archive_bytes=int(r["archive_bytes"]),
        channels=tuple(str(c) for c in r["channels"]),
        since=_when(r["since"]),
        until=_when(r["until"]),
        team_id=str(r["team_id"]),
        preview=str(r["preview"]),
        preview_sha256=str(r["preview_sha256"]),
        expires_at=_when(r["expires_at"]),
        counts=str(r["counts"]),
        checkpoint=str(r["checkpoint"]),
        started_at=_when(r["started_at"]),
        ended_at=_when(r["ended_at"]),
    )


def _decision_of(org: str, namespace: str, r: Mapping[str, Any]) -> DecisionRow:
    return DecisionRow(
        org=org,
        namespace=namespace,
        source_name=str(r["source_name"]),
        source_id=str(r["source_id"]),
        job_id=str(r["job_id"]),
        row_kind=str(r["row_kind"]),
        decided_by=str(r["decided_by"]),
        created_at=utc_instant(r["created_at"]),
        decided_sha256=str(r["decided_sha256"]),
        reason=str(r["reason"]),
        preview=str(r["preview"]),
        preview_sha256=str(r["preview_sha256"]),
        expires_at=_when(r["expires_at"]),
    )


def _views(org: str, rows: Iterable[Mapping[str, Any]]) -> list[JobView]:
    """The jobs among `rows`, newest first; decision rows of a job whose own row is not
    there build none."""
    jobs: dict[tuple[str, str, str], JobRow] = {}
    decisions: dict[tuple[str, str, str], dict[str, DecisionRow]] = defaultdict(dict)
    for r in rows:
        kind = str(r["row_kind"])
        if kind != "job" and kind not in DECISION_KINDS:
            continue
        ns = str(r["namespace"])
        key = (ns, str(r["source_name"]), str(r["job_id"]))
        if kind == "job":
            jobs[key] = _job_of(org, ns, r)
        else:
            decisions[key][kind] = _decision_of(org, ns, r)
    views = [JobView(job, decisions.get(key, {})) for key, job in jobs.items()]
    return sorted(views, key=lambda v: (v.job.created_at, v.job.job_id), reverse=True)


async def _decision_read(sql: str, params: dict[str, Any], client: _CHClient) -> list[JobView]:
    with sequential_reads():
        rows = await client.query_all(sql, params=params, settings=decision_settings())
    return _views(str(params["org"]), rows)


async def job(
    org: str, namespace: str, source: str, job_id: str, *, ch: _CHClient | None = None
) -> JobView | None:
    """One job of the source with its decisions; None when it has no job row."""
    views = await _decision_read(
        f"SELECT namespace, {_COLUMNS} FROM {TABLE} FINAL "
        f"PREWHERE {_SOURCE} AND job_id = {{job:String}} AND {_VIEW_ROWS}",
        {"org": org, "ns": namespace, "src": source, "job": job_id},
        ch or _default_client(),
    )
    return views[0] if views else None


async def jobs_of(
    org: str, namespace: str, source: str, *, limit: int = 5, ch: _CHClient | None = None
) -> list[JobView]:
    """The source's newest `limit` jobs with their decisions, newest first: the read behind
    the one open job of a source, so two dry runs on replicas a moment apart cannot both
    miss the other's job."""
    return await _decision_read(
        f"SELECT namespace, {_COLUMNS} FROM {TABLE} FINAL PREWHERE {_SOURCE} AND {_VIEW_ROWS} "
        f"AND job_id IN (SELECT job_id FROM {TABLE} FINAL WHERE {_SOURCE} AND row_kind = 'job' "
        "ORDER BY created_at DESC, job_id DESC LIMIT {lim:UInt32})",
        {"org": org, "ns": namespace, "src": source, "lim": int(limit)},
        ch or _default_client(),
    )


async def active_in_org(org: str, *, ch: _CHClient | None = None) -> list[JobView]:
    """The org's jobs that moved within JOB_STALL (their row, a confirm or an undo:
    `archive_jobs.last_change`), for the caps; the caller keeps those `effective_state`
    reads as active. Few rows: at most a few jobs a source."""
    return await _decision_read(
        f"SELECT namespace, {_COLUMNS} FROM {TABLE} FINAL "
        f"PREWHERE org = {{org:String}} AND {_VIEW_ROWS} AND job_id IN ("
        f"SELECT job_id FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND row_kind IN ('job', 'confirm', 'undo') GROUP BY job_id "
        "HAVING greatest(maxIf(changed_at, row_kind = 'job'), "
        "maxIf(created_at, row_kind IN ('confirm', 'undo'))) "
        f"> now64(3) - INTERVAL {_STALL_S} SECOND)",
        {"org": org},
        ch or _default_client(),
    )


async def import_copies(
    org: str,
    namespace: str,
    prefix: str,
    tag: str,
    job_id: str,
    *,
    after: str,
    limit: int = 1000,
    ch: _CHClient | None = None,
) -> list[tuple[str, int]]:
    """One page of (address, revision), in address order past `after`, of the live copies
    under the job's address `prefix` whose head the job wrote: the sync worker's, under the
    source's `tag`, carrying the job in `source_import_job`. The prefix bounds the read to
    the source's key range of the documents table. What an undo removes, so it reads as a
    decision."""
    client = ch or _default_client()
    with sequential_reads():
        rows = await client.query_all(
            "SELECT source_uri, revision FROM loom.documents FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND startsWith(source_uri, {prefix:String}) AND source_uri > {after:String} "
            "AND has(tags, {tag:String}) AND actor = {actor:String} AND superseded_at IS NULL "
            "AND JSONExtractString(metadata, 'source_import_job') = {job:String} "
            "ORDER BY source_uri LIMIT {lim:UInt32}",
            params={
                "org": org,
                "ns": namespace,
                "prefix": prefix,
                "after": after,
                "tag": tag,
                "actor": SYNC_WORKER_ACTOR,
                "job": job_id,
                "lim": int(limit),
            },
            settings=decision_settings(),
        )
    return [(str(r["source_uri"]), int(r["revision"])) for r in rows]


def _listed(states: Iterable[str]) -> str:
    return ", ".join(f"'{s}'" for s in sorted(states))


# A job row's fresh term: moved (its row, a confirm or an undo) within JOB_STALL.
_FRESH = f"moved > now64(3) - INTERVAL {_STALL_S} SECOND"
# The stored states that hold while fresh, unless a source's removal ended them.
_RUNNING = _listed(s for s in JOB_STATES if s in HOLDING and s != "previewed")
# The holding states no build stores, which `live_state` reads back as they are.
_HELD_AS_STORED = _listed(HOLDING - set(JOB_STATES))

# The part hashes the namespace's jobs hold, built from the domain's constants (no caller
# value enters the text; it binds only org and ns), one scan with no join. It holds exactly
# what `holds_parts(effective_state(view, now))` holds:
# - a stored previewing or running job while fresh, unless a source's removal cancelled it
#   (a person's cancel reads cancelling, which holds);
# - a stored previewed job no cancel ended, confirmed (queued) while fresh, unconfirmed
#   until its expiry;
# - a stored queued or cancelling job, or one in a state this build does not know, while
#   fresh;
# - never another stored state: an ended one, which a pending undo does not make holding,
#   or a derived one that does not hold.
ARCHIVE_HELD_SQL: Final = (
    "SELECT arrayJoin(parts) AS sha FROM ("
    " SELECT anyIf(state, row_kind = 'job') AS job_state,"
    " anyIf(part_sha256, row_kind = 'job') AS parts,"
    " anyIf(expires_at, row_kind = 'job') AS expires,"
    " greatest(maxIf(changed_at, row_kind = 'job'),"
    " maxIf(created_at, row_kind IN ('confirm', 'undo'))) AS moved,"
    " countIf(row_kind = 'job') > 0 AS has_job,"
    " countIf(row_kind = 'confirm') > 0 AS confirmed,"
    " countIf(row_kind = 'cancel') > 0 AS cancelled,"
    f" countIf(row_kind = 'cancel' AND reason = '{SOURCE_REMOVED}') > 0 AS removed"
    f" FROM {TABLE} FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String}"
    " AND row_kind IN ('job', 'confirm', 'cancel', 'undo')"
    " GROUP BY job_id"
    ") WHERE has_job AND ("
    f"(job_state IN ({_RUNNING}) AND NOT removed AND {_FRESH})"
    " OR (job_state = 'previewed' AND NOT cancelled"
    f" AND ((confirmed AND {_FRESH}) OR (NOT confirmed AND expires > now64(3))))"
    f" OR ((job_state IN ({_HELD_AS_STORED}) OR job_state NOT IN ({_listed(KNOWN)}))"
    f" AND {_FRESH}))"
)
