"""Statements over `loom.code_pr_decision_reads`: the merged PR descriptions read-back
reads, one row per PR, stripped body and return of that body.

ReplacingMergeTree(version) on (org, namespace, pr_number, body_sha256, requeue), the
namespace being the repository's trunk. The PR history pass queues a row
(`server.code.app.pr_decision_queue`) and the read-back worker marks it
(`server.code.workers.pr_decisions`); every read here is FINAL on the
`(org, namespace)` prefix.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.code.domain.pr_decisions import RETRY_BASE_S, RETRY_MAX_S, ReadState
from server.core.ch_writes import batched_insert_settings, encodable_row
from server.core.datetimes import to_naive_utc
from server.core.hashing import hash_text
from server.core.repo_base import query_all_sliced
from server.memory.domain.lineage import EXTRACTOR_AGENT

TABLE: Final = "loom.code_pr_decision_reads"
# Every enqueue writes this version, and every mark of the worker a later one, so a key
# queued again never replaces a row the worker marked, whatever the clocks say.
QUEUED_VERSION: Final = 1
# What every mark of a row read or skipped writes: no PR text outlives its read.
BLANK: Final[Mapping[str, Any]] = {"title": "", "body": "", "block_claims": ()}


@dataclass(frozen=True, slots=True)
class ReadRow:
    """One row, every column: a version carries them all, so FINAL never serves a
    default in place of a value."""

    org: str
    namespace: str
    pr_number: int
    body_sha256: str
    repo_id: str
    title: str
    body: str
    block_claims: tuple[str, ...]
    files: tuple[str, ...]
    merged_at: datetime  # naive UTC
    author_association: str
    forge: str  # github | forgejo
    queued_at: datetime  # naive UTC
    # The rows read-back writes from it are the extractor's, team-scoped.
    agent: str = EXTRACTOR_AGENT
    user_id: str = "-"
    session_id: str = "-"
    requeue: int = 0  # the n-th return of the PR's description to this body
    state: ReadState = "queued"
    reason: str = ""
    attempts: int = 0
    read_at: datetime | None = None
    decisions_written: int = 0
    decisions_already_in_block: int = 0
    version: int = QUEUED_VERSION


class Head(NamedTuple):
    """A body the table holds for a PR, in any state."""

    body_sha256: str
    requeue: int
    queued_at: datetime  # naive UTC
    attempts: int  # the worker's reads of it, failed ones included


def tried(bodies: Iterable[Head]) -> bool:
    """Read-back read one of a PR's bodies, or tried to: the trunk may hold decisions that
    body stated, so a later body of the PR is read however short it is, and the read
    retires what it no longer states."""
    return any(h.attempts for h in bodies)


async def heads(ch: Any, org: str, ns: str, prs: Sequence[int]) -> dict[int, list[Head]]:
    """Every row the table holds for each of `prs`, in any state: what the enqueue and the
    worker decide by. A PR with no row is absent. The numbers are bound a slice at a time."""
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT pr_number, body_sha256, requeue, queued_at, attempts FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND pr_number IN {{prs:Array(UInt32)}}
        """,
        {"org": org, "ns": ns, "prs": sorted(set(prs))},
        "prs",
    )
    out: dict[int, list[Head]] = {}
    for r in rows:
        out.setdefault(int(r["pr_number"]), []).append(
            Head(
                hash_text(r["body_sha256"]),
                int(r["requeue"]),
                to_naive_utc(r["queued_at"]),
                int(r["attempts"]),
            )
        )
    return out


async def enqueue(ch: Any, rows: Sequence[ReadRow]) -> None:
    """The queued rows in one insert, each string valid Unicode."""
    if rows:
        await ch.insert(
            TABLE, [encodable_row(asdict(r)) for r in rows], settings=batched_insert_settings()
        )


_COLUMNS: Final = ", ".join(f.name for f in fields(ReadRow))
_NS_PER_S: Final = 1_000_000_000  # not a setting: a unit


def _row(r: Mapping[str, Any]) -> ReadRow:
    return ReadRow(
        **{
            **r,
            "body_sha256": hash_text(r["body_sha256"]),
            "block_claims": tuple(r["block_claims"]),
            "files": tuple(r["files"]),
            "merged_at": to_naive_utc(r["merged_at"]),
            "queued_at": to_naive_utc(r["queued_at"]),
            "read_at": to_naive_utc(r["read_at"]),
        }
    )


async def due(ch: Any, org: str, ns: str, *, now_ns: int, limit: int) -> list[ReadRow]:
    """The trunk's queued rows whose read is due, oldest merge first, then PR number, then
    oldest queued. A row with failed reads waits min(RETRY_MAX_S, RETRY_BASE_S *
    2 ** (attempts - 1)) after its last mark, whose version is the mark's time (`mark`):
    the filter is in the statement, so rows waiting out a backoff never fill the LIMIT
    ahead of a due one."""
    # ClickHouse may evaluate both sides of the OR: the exponent is never negative, and
    # 16 keeps the product inside UInt64 whatever `attempts` holds.
    rows = await ch.query_all(
        f"""
        SELECT {_COLUMNS} FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND state = 'queued'
          AND (attempts = 0 OR version + least({{max_ns:UInt64}}, {{base_ns:UInt64}}
               * bitShiftLeft(toUInt64(1), least(greatest(attempts, 1) - 1, 16)))
               <= {{now_ns:UInt64}})
        ORDER BY merged_at, pr_number, queued_at
        LIMIT {{limit:UInt32}}
        """,
        {
            "org": org,
            "ns": ns,
            "now_ns": now_ns,
            "base_ns": RETRY_BASE_S * _NS_PER_S,
            "max_ns": RETRY_MAX_S * _NS_PER_S,
            "limit": limit,
        },
    )
    return [_row(r) for r in rows]


async def mark(ch: Any, row: ReadRow, **changes: Any) -> ReadRow:
    """Write the row's next version with `changes`, at the time of the mark in
    nanoseconds and past the version read, so it outranks the queued version and every
    mark before it. Returns the row written."""
    marked = replace(row, **changes, version=max(row.version + 1, time.time_ns()))
    await ch.insert(TABLE, [encodable_row(asdict(marked))])
    return marked


async def read_today(ch: Any, org: str, ns: str, *, since: datetime) -> int:
    """The trunk's PRs read since `since`, the start of the UTC day."""
    row = await ch.query_one(
        f"""
        SELECT count() AS n FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND state = 'read' AND read_at >= {{since:DateTime64(3)}}
        """,
        {"org": org, "ns": ns, "since": since},
    )
    return int(row["n"]) if row else 0
