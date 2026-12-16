"""Statements over `loom.code_pr_decision_reads`: the merged PR descriptions read-back
reads, one row per PR, stripped body and return of that body.

ReplacingMergeTree(version) on (org, namespace, pr_number, body_sha256, requeue), the
namespace being the repository's trunk. The PR history pass queues a row
(`server.code.app.pr_decision_queue`); every read here is FINAL on the
`(org, namespace)` prefix.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.code.domain.pr_decisions import ReadState
from server.core.ch_writes import batched_insert_settings, encodable_row
from server.core.datetimes import to_naive_utc
from server.core.hashing import hash_text
from server.core.repo_base import query_all_sliced
from server.memory.domain.lineage import EXTRACTOR_AGENT

TABLE: Final = "loom.code_pr_decision_reads"
# Every enqueue writes this version, and every mark of the worker a later one, so a key
# queued again never replaces a row the worker marked, whatever the clocks say.
QUEUED_VERSION: Final = 1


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


async def heads(ch: Any, org: str, ns: str, prs: Sequence[int]) -> dict[int, list[Head]]:
    """Every row the table holds for each of `prs`, in any state: what the enqueue decides
    by. A PR with no row is absent. The numbers are bound a slice at a time."""
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT pr_number, body_sha256, requeue, queued_at FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND pr_number IN {{prs:Array(UInt32)}}
        """,
        {"org": org, "ns": ns, "prs": sorted(set(prs))},
        "prs",
    )
    out: dict[int, list[Head]] = {}
    for r in rows:
        out.setdefault(int(r["pr_number"]), []).append(
            Head(hash_text(r["body_sha256"]), int(r["requeue"]), to_naive_utc(r["queued_at"]))
        )
    return out


async def enqueue(ch: Any, rows: Sequence[ReadRow]) -> None:
    """The queued rows in one insert, each string valid Unicode."""
    if rows:
        await ch.insert(
            TABLE, [encodable_row(asdict(r)) for r in rows], settings=batched_insert_settings()
        )
