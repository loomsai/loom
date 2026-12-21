"""The suggestion store on a real ClickHouse: a suggestion reads back with every column it
was written with, a new version replaces the old, the due read skips leased and old jobs,
the page cursor walks every pending suggestion once, a read of some keys' kinds answers
every one past newer links, pending kinds come newest first, and a revision's read finds
the suggestions bound to it at either end."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.memory.domain import link_suggestions as domain
from server.memory.store import link_suggestions as store
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.unit.test_link_suggestions_store import job_row, suggestion

# DateTime64(3) keeps milliseconds; whole seconds compare exactly.
NOW = naive_utc_now().replace(microsecond=0)


@pytest.fixture(autouse=True)
async def _ch() -> AsyncIterator[None]:
    async with stores():
        yield


def _link(org: str, n: int, **over: Any) -> dict[str, Any]:
    """The pending link suggestion `n` of `org`'s namespace `team`, from `k{n}` to `t{n}`."""
    fp = domain.fingerprint_link(org, "team", f"k{n}", "depends_on", f"t{n}")
    ends = {"memory_key": f"k{n}", "from_key": f"k{n}", "to_key": f"t{n}", "target_key": f"t{n}"}
    return suggestion(org=org, fingerprint=fp, **({"suggested_at": NOW} | ends | over))


def _kind(org: str, key: str, kind: str, **over: Any) -> dict[str, Any]:
    fp = domain.fingerprint_kind(org, "team", key, kind)
    made = {"type": "kind", "relation": "", "suggested_kind": kind, "suggested_at": NOW}
    ends = {"memory_key": key, "from_key": key, "to_key": "", "target_key": ""}
    return suggestion(org=org, fingerprint=fp, **(made | ends | over))


def _job(org: str, capture_id: str, **over: Any) -> dict[str, Any]:
    return job_row(
        **({"org": org, "capture_id": capture_id, "enqueued_at": NOW, "updated_at": NOW} | over)
    )


async def test_put_and_read_by_fingerprint() -> None:
    org = unique_org("sugg-read")
    written = _link(org, 1, owners=["process:a@example.test", "human:user:b@example.test"])
    await store.put_suggestions([written])
    found = await store.by_fingerprints(org, "team", [written["fingerprint"]])
    [row] = found.values()
    assert list(found) == [written["fingerprint"]]
    assert row | {"fingerprint": hash_text(row["fingerprint"])} == written
    [by_id] = await store.by_ids(org, "team", [written["id"]])
    assert hash_text(by_id["fingerprint"]) == written["fingerprint"]


async def test_a_new_version_replaces_the_old() -> None:
    org = unique_org("sugg-version")
    pending = _link(org, 1)
    await store.put_suggestions([pending])
    later = NOW + timedelta(minutes=5)
    rejected = store.suggestion_version(
        pending, state="rejected", now=later, decided_by="human:ana", decided_at=later
    )
    await store.put_suggestions([rejected])
    refusal = store.rejection_row(pending, now=later)
    await store.put_rejections([refusal])
    [row] = (await store.by_fingerprints(org, "team", [pending["fingerprint"]])).values()
    assert (row["state"], row["reason"], row["quote"]) == ("rejected", "", "")
    assert (row["decided_by"], row["decided_at"]) == ("human:ana", later)
    assert row["first_seen_at"] == pending["first_seen_at"]
    assert row["retain_until"] == later + domain.DECIDED_KEEP
    assert await store.rejected(org, "team", [pending["fingerprint"]]) == {pending["fingerprint"]}
    [kept] = await get_client().query_all(
        "SELECT * FROM loom.memory_suggestion_rejections WHERE org = {org:String}",
        params={"org": org},
    )
    assert kept | {"fingerprint": hash_text(kept["fingerprint"])} == refusal
    assert await store.pending_count(org, "team", now=NOW) == 0


async def test_due_jobs_skips_leased_and_old() -> None:
    org = unique_org("sugg-jobs")
    jobs = [
        _job(org, "owed", enqueued_at=NOW - timedelta(hours=1)),
        _job(org, "lapsed", state="running", lease_until=NOW - timedelta(seconds=1)),
        _job(org, "leased", state="running", lease_until=NOW + timedelta(minutes=3)),
        _job(org, "done", state="done"),
        _job(org, "old", enqueued_at=NOW - timedelta(days=2)),
    ]
    await store.put_jobs(jobs)
    # The reads take every org's jobs: keep this test's.
    due = [
        r for r in await store.due_jobs(limit=10_000, exclude_orgs=[], now=NOW) if r["org"] == org
    ]
    assert [r["capture_id"] for r in due] == ["owed", "lapsed"]
    refused = await store.due_jobs(limit=10_000, exclude_orgs=[org], now=NOW)
    assert org not in {r["org"] for r in refused}
    stale = await store.stale_jobs(now=NOW, limit=10_000)
    assert [r["capture_id"] for r in stale if r["org"] == org] == ["old"]
    owed = store.Job.from_row(due[0])
    assert owed.as_row() == jobs[0]
    await store.put_jobs([store.job_version(owed, now=NOW, state="running", attempts=1)])
    claimed = await store.job(org, "team", "owed")
    assert claimed is not None and (claimed["state"], claimed["attempts"]) == ("running", 1)
    assert claimed["enqueued_at"] == owed.enqueued_at


async def test_pending_page_cursor_walks_every_row() -> None:
    org = unique_org("sugg-page")
    at = [NOW, NOW, NOW - timedelta(minutes=1), NOW - timedelta(minutes=2), NOW]
    rows = [_link(org, n, suggested_at=t) for n, t in enumerate(at)]
    expired = _link(org, 9, expires_at=NOW - timedelta(seconds=1))
    await store.put_suggestions([*rows, expired])
    walked: list[str] = []
    after = None
    while page := await store.pending_page(org, "team", now=NOW, after=after, scan=2):
        walked += [hash_text(r["fingerprint"]) for r in page]
        after = (page[-1]["suggested_at"], hash_text(page[-1]["fingerprint"]))
    newest = sorted(rows, key=lambda r: (r["suggested_at"], r["fingerprint"]), reverse=True)
    assert walked == [r["fingerprint"] for r in newest]
    assert await store.pending_count(org, "team", now=NOW) == len(rows)
    named = await store.pending_for_keys(org, "team", ["t3"], now=NOW)
    assert [r["from_key"] for r in named] == ["k3"]


async def test_kind_read_answers_every_kind_past_newer_links() -> None:
    """More links name the key than a key read answers for it, all newer than its kind
    suggestions; read for its kinds alone, the key answers each of them."""
    org = unique_org("sugg-key-kinds")
    links = [
        _link(org, n, to_key="hyp", target_key="hyp", suggested_at=NOW - timedelta(seconds=n))
        for n in range(store._PER_KEY + 5)
    ]
    older = NOW - timedelta(hours=1)
    kinds = [_kind(org, "hyp", k, suggested_at=older) for k in ("hypothesis", "decision")]
    await store.put_suggestions([*links, *kinds, _kind(org, "other", "hypothesis")])
    named = await store.pending_for_keys(org, "team", ["hyp"], now=NOW)
    assert len(named) == store._PER_KEY and {r["type"] for r in named} == {"link"}
    only = await store.pending_for_keys(org, "team", ["hyp"], now=NOW, kinds_only=True)
    assert sorted(r["suggested_kind"] for r in only) == ["decision", "hypothesis"]


async def test_pending_kind_rows_newest_first() -> None:
    org = unique_org("sugg-kinds")
    await store.put_suggestions(
        [
            _kind(org, "a", "requirement", suggested_at=NOW - timedelta(minutes=3)),
            _kind(
                org,
                "b",
                "experiment",
                suggested_status="done",
                suggested_at=NOW - timedelta(minutes=1),
            ),
            _kind(org, "c", "hypothesis", suggested_status="open"),
            _kind(org, "d", "decision", held=1),
            _kind(org, "e", "decision"),
        ]
    )
    rows = await store.pending_kind_rows(org, "team", exclude_keys=["e"], now=NOW)
    assert rows == [
        ("c", "hypothesis", "open"),
        ("b", "experiment", "done"),
        ("a", "requirement", ""),
    ]


async def test_pending_naming_matches_either_end() -> None:
    org = unique_org("sugg-naming")
    rev = "c" * 64
    rows = [
        _link(org, 1, memory_key="k", from_key="k", memory_sha256=rev),
        _link(org, 2, target_key="k", to_key="k", target_memory_id="m-1", target_sha256=rev),
        _link(org, 3, memory_key="k", from_key="k", memory_sha256="d" * 64),
    ]
    await store.put_suggestions(rows)
    named = await store.pending_naming(org, "team", "k", "m-1", rev)
    assert sorted(r["id"] for r in named) == sorted(r["id"] for r in rows[:2])
    by_row = await store.pending_for_rows(org, "team", ["m-1"])
    assert sorted(r["id"] for r in by_row) == sorted(r["id"] for r in rows)
