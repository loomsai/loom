"""The PR history pass's read-back queue against a real ClickHouse, in this process: a
trunk whose read-back switch is on queues a merged PR's description once per stripped
body, queues it again when the description returns to an earlier body, and the trunk
namespace's erasure takes the queue's rows.

The repository is a registry entry of a fresh org; the switch's state row is written as
`code.repo.set_pr_decisions` writes it, with read-back on.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.clients.github import MergedPR
from server.code.app import pr_decision_queue, pr_decisions_state
from server.code.domain.index.repos import RepoConfig, set_registry_repos
from server.code.domain.pr_decisions import PrDecisionsState
from server.code.domain.pr_lexemes import strip_for_read_back
from server.code.store.index import pr_decision_reads
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text, sha256_text
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

A = "Keep the part size at 8 MiB: larger parts raise the cost of each retry."
B = "Keep the part size at 16 MiB: the store caps a file at 10,000 parts."


@pytest.fixture
async def trunk() -> AsyncIterator[RepoConfig]:
    """`acme/shop`'s trunk under a fresh org, with read-back turned on an hour ago."""
    await get_client().connect()
    org = unique_org("prqueue")
    entry = RepoConfig(
        org=org,
        namespace=f"code-shop-{uuid.uuid4().hex[:6]}",
        repo="acme/shop",
        git_dir="",
        git_remote="https://github.com/acme/shop.git",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([entry], frozenset())
    since = naive_utc_now().replace(microsecond=0) - timedelta(hours=1)
    await pr_decisions_state.write_state(
        org, entry.namespace, PrDecisionsState(read_back=True, read_back_since=since, set_at=since)
    )
    yield entry
    set_registry_repos([], frozenset())


def _pr(body: str) -> MergedPR:
    at = naive_utc_now().replace(microsecond=0)
    return MergedPR(
        number=42,
        title="Part size",
        author="ana",
        labels=[],
        merge_commit_sha="f" * 40,
        merged_at=at,
        updated_at=at,
        files=["src/upload.py"],
        body=body,
        author_association="CONTRIBUTOR",
    )


async def _rows(cfg: RepoConfig) -> list[dict[str, Any]]:
    rows = await get_client().query_all(
        f"SELECT * FROM {pr_decision_reads.TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY queued_at, requeue",
        {"org": cfg.org, "ns": cfg.namespace},
    )
    return [{**r, "body_sha256": hash_text(r["body_sha256"])} for r in rows]


def _stored(row: dict[str, Any]) -> dict[str, Any]:
    """A read-back row in the shape `ReadRow` holds."""
    return {
        **row,
        "block_claims": tuple(row["block_claims"]),
        "files": tuple(row["files"]),
        "merged_at": row["merged_at"].replace(tzinfo=None),
        "queued_at": row["queued_at"].replace(tzinfo=None),
    }


async def test_enqueue_is_idempotent(trunk: RepoConfig) -> None:
    pr = _pr(A)
    assert await pr_decision_queue.enqueue_reads(trunk, [pr]) == pr_decision_queue.Queued(1, 0)
    assert await pr_decision_queue.enqueue_reads(trunk, [pr]) == pr_decision_queue.Queued(0, 1)
    [first] = await _rows(trunk)
    body = strip_for_read_back(pr.title, A)
    expected = pr_decision_reads.ReadRow(
        org=trunk.org,
        namespace=trunk.namespace,
        pr_number=42,
        body_sha256=sha256_text(body),
        repo_id=pr_decision_queue.repo_id_of_entry(trunk),
        title="Part size",
        body=body,
        block_claims=(),
        files=("src/upload.py",),
        merged_at=pr.merged_at,
        author_association="CONTRIBUTOR",
        forge="github",
        queued_at=_stored(first)["queued_at"],
    )
    assert _stored(first) == asdict(expected)
    held = await pr_decision_reads.heads(get_client(), trunk.org, trunk.namespace, [42, 43])
    assert held == {42: [pr_decision_reads.Head(sha256_text(body), 0, expected.queued_at, 0)]}

    # B is a new body; the return to A is a new row, and A's first row stays as it was.
    assert await pr_decision_queue.enqueue_reads(trunk, [_pr(B)]) == pr_decision_queue.Queued(1, 0)
    assert await pr_decision_queue.enqueue_reads(trunk, [_pr(A)]) == pr_decision_queue.Queued(1, 0)
    assert await pr_decision_queue.enqueue_reads(trunk, [_pr(A)]) == pr_decision_queue.Queued(0, 1)
    rows = await _rows(trunk)
    assert [(r["body"], r["requeue"]) for r in rows] == [(body, 0), (rows[1]["body"], 0), (body, 1)]
    assert rows[1]["body"] == strip_for_read_back(pr.title, B)
    assert _stored(rows[0]) == asdict(expected)


async def test_namespace_purge_erases_reads(trunk: RepoConfig) -> None:
    from server.code.app.index.retire import code_tables_keyed_by_namespace, refresh_code_views
    from server.erasure.store import steps_memory

    await pr_decision_queue.enqueue_reads(trunk, [_pr(A)])
    assert len(await _rows(trunk)) == 1
    await steps_memory.purge_code_index_by_namespace(
        trunk.org,
        trunk.namespace,
        code_tables=code_tables_keyed_by_namespace,
        refresh_views=refresh_code_views,
    )
    assert await _rows(trunk) == []


async def test_a_pr_merged_before_read_back_is_not_queued(trunk: RepoConfig) -> None:
    old = replace(_pr(A), merged_at=datetime(2020, 1, 1))
    assert await pr_decision_queue.enqueue_reads(trunk, [old]) == pr_decision_queue.Queued()
    assert await _rows(trunk) == []


def _read_row(cfg: RepoConfig, n: int, merged_at: datetime, **kw: Any) -> pr_decision_reads.ReadRow:
    body = f"Body of PR {n}: keep the part size at 8 MiB."
    return pr_decision_reads.ReadRow(
        org=cfg.org,
        namespace=cfg.namespace,
        pr_number=n,
        body_sha256=sha256_text(body),
        repo_id=pr_decision_queue.repo_id_of_entry(cfg),
        title=f"PR {n}",
        body=body,
        block_claims=(),
        files=("src/upload.py",),
        merged_at=merged_at,
        author_association="MEMBER",
        forge="github",
        queued_at=merged_at + timedelta(minutes=1),
        **kw,
    )


_S = 1_000_000_000


async def _due(cfg: RepoConfig, now_ns: int, limit: int = 100) -> list[int]:
    rows = await pr_decision_reads.due(
        get_client(), cfg.org, cfg.namespace, now_ns=now_ns, limit=limit
    )
    return [r.pr_number for r in rows]


async def test_marks_survive_a_second_enqueue(trunk: RepoConfig) -> None:
    """Fails when a key queued again replaces the worker's mark: the queued version is
    always below a mark's."""
    await pr_decision_queue.enqueue_reads(trunk, [_pr(A)])
    [queued] = await _rows(trunk)
    ch = get_client()
    await pr_decision_reads.mark(
        ch, pr_decision_reads.ReadRow(**_stored(queued)), state="read", **pr_decision_reads.BLANK
    )
    await pr_decision_reads.enqueue(ch, [pr_decision_reads.ReadRow(**_stored(queued))])
    [row] = await _rows(trunk)
    assert (row["state"], row["body"]) == ("read", "")


async def test_due_orders_oldest_merge_first(trunk: RepoConfig) -> None:
    """Fails when `due` answers in another order than oldest merge first, or answers a row
    already read."""
    at = naive_utc_now().replace(microsecond=0) - timedelta(minutes=30)
    ch = get_client()
    await pr_decision_reads.enqueue(
        ch,
        [
            _read_row(trunk, 3, at + timedelta(minutes=2)),
            _read_row(trunk, 1, at + timedelta(minutes=3)),
            _read_row(trunk, 2, at),
            _read_row(trunk, 4, at - timedelta(minutes=1), state="read", version=5),
        ],
    )
    assert await _due(trunk, time.time_ns()) == [2, 3, 1]


async def test_due_leaves_out_rows_in_backoff(trunk: RepoConfig) -> None:
    """Fails when rows waiting out a backoff fill the LIMIT ahead of a row never tried,
    or a row is due before its wait (5 minutes after one failure, 10 after two)."""
    now = time.time_ns()
    at = naive_utc_now().replace(microsecond=0) - timedelta(hours=1)
    waiting = [
        _read_row(trunk, 100 + i, at + timedelta(seconds=i), attempts=1, version=now)
        for i in range(101)
    ]
    fresh = _read_row(trunk, 1, at + timedelta(minutes=10))
    twice = _read_row(trunk, 2, at + timedelta(minutes=11), attempts=2, version=now - 6 * 60 * _S)
    await pr_decision_reads.enqueue(get_client(), [*waiting, fresh, twice])
    # PR 2 failed twice, six minutes ago: it waits ten minutes from its mark
    assert await _due(trunk, now) == [1]
    assert await _due(trunk, now + 3 * 60 * _S, limit=200) == [1]
    later = await _due(trunk, now + 5 * 60 * _S, limit=200)
    assert later == [r.pr_number for r in waiting] + [1, 2]


async def test_due_backoff_stops_at_six_hours(trunk: RepoConfig) -> None:
    """Fails when the wait keeps doubling past six hours, or overflows for a row with
    many attempts."""
    now = time.time_ns()
    at = naive_utc_now().replace(microsecond=0) - timedelta(days=1)
    row = _read_row(trunk, 7, at, attempts=40, version=now - (6 * 3600 + 1) * _S)
    await pr_decision_reads.enqueue(get_client(), [row])
    assert await _due(trunk, now) == [7]
    assert await _due(trunk, now - 2 * _S) == []


async def test_read_today_counts_today_only(trunk: RepoConfig) -> None:
    """Fails when the daily cap counts a read from before the start of the UTC day, or a
    row not read."""
    midnight = naive_utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    at = midnight - timedelta(days=2)
    await pr_decision_reads.enqueue(
        get_client(),
        [
            _read_row(
                trunk, 1, at, state="read", read_at=midnight - timedelta(minutes=1), version=2
            ),
            _read_row(trunk, 2, at, state="read", read_at=midnight, version=2),
            _read_row(trunk, 3, at, state="skipped", reason="too_short", version=2),
            _read_row(trunk, 4, at),
        ],
    )
    n = await pr_decision_reads.read_today(get_client(), trunk.org, trunk.namespace, since=midnight)
    assert n == 1
