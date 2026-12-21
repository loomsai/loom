"""Typed reads over the loom.audit_log table.

The row_hash is per-row (SHA-256 of the canonical row), not a chain. This repo
does not compute it — that lives in `server.observability.audit`; appends go
through the audit writer. Reads here: trace by request_id, recent events by
(org, namespace), and the audit-verifier worker's span pages.

Checkpoints (loom.audit_checkpoints) are the one thing this repo writes: the
verifier seals closed windows through `insert_checkpoint` and recounts them
through `window_stats`; its progress and requeue rows are audit rows (`audit.emit_strict`).
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict

from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client
from server.insights.domain.audit_checkpoints import Checkpoint


class AuditRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    ts: datetime
    event_type: str
    org: str
    namespace: str
    actor: str
    subject: str
    request_id: str
    row_hash: str = ""


def _hydrate(row: dict[str, Any]) -> AuditRow:
    return AuditRow(
        ts=row["ts"],
        event_type=row["event_type"],
        org=row["org"],
        namespace=row["namespace"],
        actor=row["actor"],
        subject=row["subject"],
        request_id=row["request_id"],
        # FixedString(64): bytes from the native client, NULs when never set
        row_hash=hash_text(row.get("row_hash")),
    )


async def list_by_request_id(
    request_id: str,
    *,
    ch: _CHClient | None = None,
    limit: int = 100,
) -> list[AuditRow]:
    """Trace every event tagged with this request_id (uses the request_id skip index)."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT ts, event_type, org, namespace, actor,
               subject, request_id, row_hash
        FROM loom.audit_log
        WHERE request_id = {rid:String}
        ORDER BY ts ASC
        LIMIT {limit:UInt32}
        """,
        params={"rid": request_id, "limit": int(limit)},
    )
    return [_hydrate(r) for r in rows]


def _ts_sql(ts: datetime) -> str:
    """`ts` as an explicit UTC literal rather than a bound param, to dodge
    clickhouse-connect's naive-datetime TZ binding."""
    if ts.tzinfo is not None:
        ts = ts.astimezone(UTC).replace(tzinfo=None)
    literal = ts.strftime("%Y-%m-%d %H:%M:%S.") + f"{ts.microsecond // 1000:03d}"
    return f"toDateTime64('{literal}', 3, 'UTC')"


# The rows about one document: removed, deferred, purged or rewritten by Loom, a legal
# hold's wait for it ended, and deleted, moved, restored or excluded by a person or a
# sync. Three ways name it: the per-document rows and the exclusions by the sha256 of its
# address (`removal_audit.address_sha256`) in `address_sha256`, `address_sha256s` or
# `released_sha256s`; a sync's listed retirement and the delete a released hold lets run
# by that sha256 in `address_sha256s`; and a person's deletes, moves and restores, and a
# sync retirement written before the hash lists, by the address itself in `source_uri` or
# `source_uris`.
DOCUMENT_EVENTS = (
    "knowledge.delete",
    "knowledge.bulk_delete",
    "knowledge.move",
    "knowledge.restore",
    "knowledge.source.exclude",
    "knowledge.document.removed",
    "knowledge.document.deferred",
    "knowledge.document.purged",
    "knowledge.document.rewritten",
    "erasure.hold_wait.finished",
)
_DOCUMENT_MATCH = (
    " AND event_type IN {doc_events:Array(String)}"
    " AND (JSONExtractString(subject, 'address_sha256') IN {doc_h:Array(String)}"
    " OR hasAny(JSONExtract(subject, 'address_sha256s', 'Array(String)'), {doc_h:Array(String)})"
    " OR hasAny(JSONExtract(subject, 'released_sha256s', 'Array(String)'), {doc_h:Array(String)})"
    " OR JSONExtractString(subject, 'source_uri') IN {doc_u:Array(String)}"
    " OR hasAny(JSONExtract(subject, 'source_uris', 'Array(String)'), {doc_u:Array(String)}))"
)
# The rows that name a source's documents with their item time.
_DAY_EVENTS = ("knowledge.document.removed", "knowledge.document.deferred")
_ITEM_TIME = "parseDateTime64BestEffortOrNull(JSONExtractString(subject, 'item_time'), 3, 'UTC')"


async def removed_on_day(
    org: str, namespace: str, source: str, day: date, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """The address hashes, sorted, `limit` at most, of the `source` documents whose item
    time (a meeting's start) falls on the UTC `day` and that a `.removed` or `.deferred`
    row names. Such a row is written after the document, so after its item time: the `ts`
    bound an hour before the day (a store's clock ahead of the server's) drops none of
    them and lets the primary key skip every older granule."""
    start = datetime.combine(day, time(), UTC)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT DISTINCT JSONExtractString(subject, 'address_sha256') AS h
        FROM loom.audit_log
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND event_type IN {{types:Array(String)}}
          AND ts >= {_ts_sql(start - timedelta(hours=1))}
          AND JSONExtractString(subject, 'source') = {{source:String}}
          AND {_ITEM_TIME} >= {_ts_sql(start)}
          AND {_ITEM_TIME} < {_ts_sql(start + timedelta(days=1))}
          AND JSONExtractString(subject, 'address_sha256') != ''
        ORDER BY h
        LIMIT {{lim:UInt32}}
        """,
        params={
            "org": org,
            "ns": namespace,
            "types": list(_DAY_EVENTS),
            "source": source,
            "lim": int(limit),
        },
    )
    return [str(r["h"]) for r in rows]


async def list_page(
    org: str,
    *,
    scope_where: str,
    scope_params: dict[str, Any],
    event_type: str | None = None,
    actors: list[str] | None = None,
    since: datetime | None = None,
    before: tuple[datetime, str, str | None] | None = None,
    write: tuple[datetime, str] | None = None,
    document: tuple[list[str], list[str]] | None = None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[AuditRow]:
    """One page of an org's events, newest first: at most `limit` rows
    inside the caller-visible `scope_where` (built by the handler's
    visibility decision), whose actor is exactly one of `actors` when
    given, strictly older than the keyset `before` =
    (ts, request_id, row_hash) of the previous page's last row. Two rows can share
    a millisecond and a request id (one write's several audit rows), so the per-row
    hash breaks the tie; a cursor without the hash (row_hash None) keysets on
    (ts, request_id), and the handler then never ends a page inside one write.
    `write` = (ts, request_id) keeps only that one write's rows. `document` =
    (address hashes, addresses) keeps only the DOCUMENT_EVENTS rows that name one of
    them: a hash in `address_sha256`, `address_sha256s` or `released_sha256s`, an
    address in `source_uri` or `source_uris`."""
    ch = ch or _default_client()
    where = scope_where
    params: dict[str, Any] = {**scope_params, "org": org, "lim": int(limit)}
    if event_type is not None:
        where += " AND event_type = {et:String}"
        params["et"] = event_type
    if actors is not None:
        # ANDed with the scope: it narrows what the caller reads and widens nothing.
        where += " AND actor IN {actors:Array(String)}"
        params["actors"] = list(actors)
    if since is not None:
        # clickhouse-connect binds naive datetimes as client-local; pin UTC.
        where += " AND ts >= {since:DateTime64(3)}"
        params["since"] = since if since.tzinfo is not None else since.replace(tzinfo=UTC)
    if before is not None:
        cur_ts, cur_rid, cur_hash = before
        # Keyset via tuple comparison.
        if cur_hash is not None:
            where += (
                f" AND (ts, request_id, row_hash) < "
                f"({_ts_sql(cur_ts)}, {{c_rid:String}}, {{c_hash:FixedString(64)}})"
            )
            params["c_hash"] = cur_hash
        else:
            where += f" AND (ts, request_id) < ({_ts_sql(cur_ts)}, {{c_rid:String}})"
        params["c_rid"] = cur_rid
    if write is not None:
        where += f" AND ts = {_ts_sql(write[0])} AND request_id = {{w_rid:String}}"
        params["w_rid"] = write[1]
    if document is not None:
        where += _DOCUMENT_MATCH
        params.update(doc_events=list(DOCUMENT_EVENTS), doc_h=document[0], doc_u=document[1])
    rows = await ch.query_all(
        f"""
        SELECT ts, event_type, org, namespace, actor, subject,
               request_id, row_hash
        FROM loom.audit_log
        WHERE org = {{org:String}}
              {where}
        ORDER BY ts DESC, request_id DESC, row_hash DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [_hydrate(r) for r in rows]


# The columns of a verified row: the hashed ones, and the partition a break names.
_VERIFY_COLUMNS = (
    "toYYYYMM(ts) AS partition, ts, event_type, org, namespace, actor, subject, request_id, "
    "row_hash"
)


_K_TS = "fromUnixTimestamp64Milli({k_ts:Int64}, 'UTC')"
# (org, namespace, event_type, ts) >= the keyset's, as the primary key can read it.
_KEY_BOUND = (
    "org > {k_org:String} OR (org = {k_org:String} AND (namespace > {k_ns:String} "
    "OR (namespace = {k_ns:String} AND (event_type > {k_et:String} "
    f"OR (event_type = {{k_et:String}} AND ts >= {_K_TS})))))"
)
_KEYSET = (
    "(org, namespace, event_type, ts, request_id, row_hash) > ({k_org:String}, "
    f"{{k_ns:String}}, {{k_et:String}}, {_K_TS}, {{k_rid:String}}, {{k_hash:FixedString(64)}})"
)


async def verify_page(
    span: tuple[int, int],
    *,
    after: list[Any] | None = None,
    limit: int = 10_000,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """One page of raw rows for the audit_verifier's per-row hash check: the rows of
    the span [a, b) (epoch seconds) in sort-key order, after the keyset `after` =
    [org, namespace, event_type, ts_ms, request_id, row_hash] of the previous page's
    last row. The bound on the sort key is spelled as an OR chain, which the primary key
    prunes with (a tuple comparison it does not); request_id and row_hash are not in
    the key and break ties in the six-column keyset. Two identical rows
    have the same key, so `WITH TIES` ends a page only after every row equal to its
    last, and the next page's strict bound skips none of them."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"a": span[0] * 1000, "b": span[1] * 1000, "lim": int(limit)}
    keyset = ""
    if after is not None:
        org, ns, et, ts_ms, rid, row_hash = after
        keyset = f"AND ({_KEY_BOUND}) AND {_KEYSET}"
        params.update(
            {
                "k_org": org,
                "k_ns": ns,
                "k_et": et,
                "k_ts": int(ts_ms),
                "k_rid": rid,
                "k_hash": row_hash,
            }
        )
    return await ch.query_all(
        f"""
        SELECT {_VERIFY_COLUMNS}
        FROM loom.audit_log
        WHERE ts >= fromUnixTimestamp64Milli({{a:Int64}}, 'UTC')
          AND ts < fromUnixTimestamp64Milli({{b:Int64}}, 'UTC')
          {keyset}
        ORDER BY org, namespace, event_type, ts, request_id, row_hash
        LIMIT {{lim:UInt32}} WITH TIES
        """,
        params=params,
    )


async def latest_progress(event_type: str, *, ch: _CHClient | None = None) -> str | None:
    """The subject of the newest `event_type` row under org '-', namespace '-' (the
    verifier's progress); None when there is none."""
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT subject FROM loom.audit_log
        WHERE org = '-' AND namespace = '-' AND event_type = {et:String}
        ORDER BY ts DESC
        LIMIT 1
        """,
        params={"et": event_type},
    )
    return None if row is None else str(row["subject"])


async def system_rows_since(
    event_type: str, since: float | None, *, ch: _CHClient | None = None
) -> list[tuple[float, str, str]]:
    """(ts as epoch seconds, row_hash, subject) of the `event_type` rows under org '-',
    namespace '-' newer than `since` (epoch seconds; None: every one)."""
    ch = ch or _default_client()
    where = ""
    params: dict[str, Any] = {"et": event_type}
    if since is not None:
        where = "AND ts > fromUnixTimestamp64Milli({since:Int64}, 'UTC')"
        params["since"] = int(since * 1000)
    rows = await ch.query_all(
        f"""
        SELECT toUnixTimestamp64Milli(ts) AS ts_ms, row_hash, subject FROM loom.audit_log
        WHERE org = '-' AND namespace = '-' AND event_type = {{et:String}} {where}
        """,
        params=params,
    )
    return [(int(r["ts_ms"]) / 1000, hash_text(r.get("row_hash")), str(r["subject"])) for r in rows]


TAMPER_EVENT = "audit.tamper_detected"


async def reported_tamper_keys(since_seconds: int, *, ch: _CHClient | None = None) -> set[str]:
    """The break keys the verifier's own `audit.tamper_detected` rows of the
    last `since_seconds` already reported (their subject's `break_keys`), so
    a break is reported once, across passes and restarts. The rows sit on
    the ('-', '-', event_type) prefix of the sort key."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT subject FROM loom.audit_log
        WHERE org = '-' AND namespace = '-' AND event_type = {et:String}
          AND ts >= toDateTime64(now() - INTERVAL {s:UInt32} SECOND, 3, 'UTC')
        """,
        params={"et": TAMPER_EVENT, "s": int(since_seconds)},
    )
    keys: set[str] = set()
    for r in rows:
        try:
            subject = json.loads(str(r.get("subject") or "{}"))
        except ValueError:
            continue
        if isinstance(subject, dict):
            keys.update(str(k) for k in subject.get("break_keys") or [])
    return keys


# ----------------------------------------------------------------------
# Checkpoints over closed windows
# ----------------------------------------------------------------------


async def earliest_audit_ts(*, ch: _CHClient | None = None) -> datetime | None:
    """When the log begins; None for an empty log."""
    ch = ch or _default_client()
    row = await ch.query_one("SELECT min(ts) AS first_ts, count() AS n FROM loom.audit_log")
    if not row or not int(row.get("n") or 0):
        return None
    first = row.get("first_ts")
    return first if isinstance(first, datetime) else None


async def window_stats(
    window_start: datetime, window_end: datetime, *, ch: _CHClient | None = None
) -> tuple[int, str]:
    """(row_count, rows_digest) of the log rows in [window_start, window_end).
    The digest is the ClickHouse mirror of insights.domain.audit_checkpoints.rows_digest."""
    from server.insights.domain.audit_checkpoints import EMPTY_DIGEST, rows_digest_sql

    ch = ch or _default_client()
    row = await ch.query_one(
        f"""
        SELECT count() AS n, {rows_digest_sql("row_hash")} AS digest
        FROM loom.audit_log
        WHERE ts >= toDateTime64({{ws:DateTime}}, 3, 'UTC')
          AND ts <  toDateTime64({{we:DateTime}}, 3, 'UTC')
        """,
        params={"ws": window_start, "we": window_end},
    )
    n = int((row or {}).get("n") or 0)
    digest = str((row or {}).get("digest") or "") if n else EMPTY_DIGEST
    return n, digest or EMPTY_DIGEST


async def latest_checkpoints(limit: int, *, ch: _CHClient | None = None) -> list[Checkpoint]:
    """The most recent `limit` checkpoints, oldest first."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT window_start, window_end, row_count,
               toString(rows_digest) AS rows_digest,
               toString(prev_checkpoint_hash) AS prev_checkpoint_hash,
               toString(checkpoint_hash) AS checkpoint_hash
        FROM loom.audit_checkpoints
        ORDER BY window_start DESC
        LIMIT {lim:UInt32}
        """,
        params={"lim": int(limit)},
    )
    return [
        Checkpoint(
            window_start=r["window_start"],
            window_end=r["window_end"],
            row_count=int(r["row_count"]),
            rows_digest=str(r["rows_digest"]).rstrip("\x00"),
            prev_checkpoint_hash=str(r["prev_checkpoint_hash"]).rstrip("\x00"),
            checkpoint_hash=str(r["checkpoint_hash"]).rstrip("\x00"),
        )
        for r in reversed(rows)
    ]


async def insert_checkpoint(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert("loom.audit_checkpoints", [row])
