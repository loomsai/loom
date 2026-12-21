"""Archive import jobs against a real ClickHouse (`loom.knowledge_source_archive_imports`):
the rows read back whole and scoped, the reads leave the 'index' row out, an import's
copies page within its address prefix, the part hold the blob sweep reads holds exactly
what the domain's state rule holds, and the erasure steps delete a namespace's jobs and
blank a user's name on the decisions they made."""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._archive import (
    SOURCE_ID,
    imported_document,
    seed_decision,
    seed_imported_document,
    seed_job,
)
from tests.integration._resources import unique_org
from tests.integration._versions_kept import versions_kept

pytestmark = pytest.mark.asyncio

NS = "eng"
SRC = "eng-chat"
ALICE = "alice@example.com"
BOB = "human:bob@example.com"


def _ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client

    return get_client()


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _sha(n: int) -> str:
    return f"{n:064x}"


async def _job(org: str, state: str, *, moved: timedelta = timedelta(minutes=5), **kw: Any) -> str:
    return await seed_job(org, kw.pop("ns", NS), SRC, state=state, changed_at=_now() - moved, **kw)


async def _decide(
    org: str, job_id: str, kind: str, *, ago: timedelta = timedelta(minutes=1), **kw: Any
) -> None:
    by = kw.pop("by", f"human:{ALICE}")
    at = kw.pop("at", None) or _now() - ago
    await seed_decision(org, NS, SRC, job_id, kind, by=by, created_at=at, **kw)


async def test_a_job_and_its_decisions_read_back_whole_and_scoped() -> None:
    from server.knowledge.domain.archive_jobs import DecisionRow, JobRow, JobView, new_job_id
    from server.knowledge.store import archive_imports
    from server.memory.domain.trust import fold_principal

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-jobs")
    at = _now() - timedelta(minutes=5)
    job = JobRow(
        org=org,
        namespace=NS,
        source_name=SRC,
        source_id=SOURCE_ID,
        job_id=new_job_id(),
        state="previewed",
        created_at=at - timedelta(minutes=1),
        changed_at=at,
        error="archive_unreadable",
        paused_reason="waiting",
        upload_ids=(str(uuid.uuid4()), str(uuid.uuid4())),
        part_sha256=(_sha(1), _sha(2)),
        archive_bytes=123_456,
        channels=("C0000001", "C0000002"),
        since=at - timedelta(days=900),
        until=at - timedelta(days=30),
        team_id="T0000001",
        preview='{"threads": 3}',
        preview_sha256="cd" * 32,
        expires_at=at + timedelta(hours=24),
        counts='{"threads": 1}',
        checkpoint='{"channel": "C0000001"}',
        started_at=at - timedelta(seconds=30),
        ended_at=at - timedelta(seconds=10),
    )
    await archive_imports.insert_job(job)
    decided = [
        DecisionRow(
            org=org,
            namespace=NS,
            source_name=SRC,
            source_id=SOURCE_ID,
            job_id=job.job_id,
            row_kind="confirm",
            decided_by="Human:Alice@Example.com",
            created_at=at + timedelta(minutes=1),
            decided_sha256="cd" * 32,
        ),
        DecisionRow(
            org=org,
            namespace=NS,
            source_name=SRC,
            source_id=SOURCE_ID,
            job_id=job.job_id,
            row_kind="undo_preview",
            decided_by=BOB,
            created_at=at + timedelta(minutes=2),
            reason="cancelled",
            preview='{"documents": 2}',
            preview_sha256="ef" * 32,
            expires_at=at + timedelta(hours=1),
        ),
    ]
    for d in decided:
        await archive_imports.insert_decision(d)
    # The cross-day thread index: read only by its full key, never into a view.
    index = archive_imports.job_row(job, version=1)
    await ch.insert(archive_imports.TABLE, [{**index, "row_kind": "index", "checkpoint": "{}"}])
    # The same job id in another namespace and another org is no job of this source.
    await _job(org, "running", ns="other", job_id=job.job_id)
    await _job(unique_org("archive-jobs"), "running", job_id=job.job_id)

    want = JobView(
        job, {d.row_kind: replace(d, decided_by=fold_principal(d.decided_by)) for d in decided}
    )
    assert want.decisions["confirm"].decided_by == f"human:{ALICE}"
    assert await archive_imports.job(org, NS, SRC, job.job_id) == want
    assert await archive_imports.jobs_of(org, NS, SRC) == [want]
    active = await archive_imports.active_in_org(org)
    assert want in active and {v.job.namespace for v in active} == {NS, "other"}


async def test_a_source_s_jobs_are_its_newest_five_and_the_org_s_active_ones_moved_lately() -> None:
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-jobs")
    ids = [await _job(org, "done", moved=timedelta(hours=10 - i)) for i in range(6)]
    newest = await archive_imports.jobs_of(org, NS, SRC)
    assert [v.job.job_id for v in newest] == ids[::-1][:5]

    other = unique_org("archive-jobs")
    stale = await _job(other, "running", moved=timedelta(days=8))
    confirmed = await _job(other, "previewed", moved=timedelta(days=8))
    await _decide(other, confirmed, "confirm", ago=timedelta(minutes=2))
    fresh = await _job(other, "running")
    active = {v.job.job_id for v in await archive_imports.active_in_org(other)}
    assert active == {confirmed, fresh} and stale not in active


async def test_an_import_s_copies_are_the_sync_worker_s_pages_within_the_prefix() -> None:
    from server.core.ch import query_tag
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-jobs")
    job_id, tag, prefix = "ai_" + "d" * 24, "src:eng-chat", "chat://acme/C0000001/"
    for n in (1, 2, 3):
        await seed_imported_document(org, NS, tag, f"{prefix}t{n}", job_id, revision=2)
    await seed_imported_document(org, NS, tag, f"{prefix}t4", "ai_" + "e" * 24)  # another's
    await seed_imported_document(org, NS, tag, f"{prefix}t5", job_id, actor="human:ana")
    # A copy the job wrote that a later write replaced, and one taken out of service.
    await seed_imported_document(org, NS, tag, f"{prefix}t6", job_id)
    await seed_imported_document(org, NS, tag, f"{prefix}t6", "", version=11)
    await seed_imported_document(org, NS, tag, f"{prefix}t7", job_id, superseded_at=_now())
    # The namespace's other addresses on both sides of the prefix, the job's copies too.
    others = [
        imported_document(org, NS, tag, f"chat://acme/C000000{c}/t{n:04d}", job_id)
        for c in (0, 2)
        for n in range(1500)
    ]
    await ch.insert("loom.documents", others)

    run = uuid.uuid4().hex
    with query_tag(f"archive-copies {run}"):
        first = await archive_imports.import_copies(org, NS, prefix, tag, job_id, after="", limit=2)
        rest = await archive_imports.import_copies(org, NS, prefix, tag, job_id, after=first[-1][0])
    assert first == [(f"{prefix}t1", 2), (f"{prefix}t2", 2)]
    assert rest == [(f"{prefix}t3", 2)]
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    read = await ch.query_all(
        "SELECT ProfileEvents['SelectedParts'] AS parts, ProfileEvents['SelectedMarks'] AS marks "
        "FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {tag:String})",
        params={"tag": f"archive-copies {run}"},
    )
    # The key range bounds each read: at most a granule at either edge of each part it
    # selects, however many parts the seeded inserts are still in, never the 3,000
    # addresses around the prefix.
    assert len(read) == 2 and all(int(r["marks"]) <= 2 * int(r["parts"]) for r in read), read


# (effective state, stored state, row moved, decisions as (kind, reason, ago), expires in)
_HOLD_CASES: list[tuple[str, str, timedelta, tuple[tuple[str, str, timedelta], ...], timedelta]] = [
    ("previewing", "previewing", timedelta(minutes=5), (), timedelta(0)),
    ("running", "running", timedelta(minutes=5), (), timedelta(0)),
    ("stalled", "running", timedelta(days=8), (), timedelta(0)),
    (
        "cancelling",
        "running",
        timedelta(minutes=5),
        (("cancel", "", timedelta(minutes=1)),),
        timedelta(0),
    ),
    (
        "cancelled",
        "running",
        timedelta(minutes=5),
        (("cancel", "source_removed", timedelta(minutes=1)),),
        timedelta(0),
    ),
    ("previewed", "previewed", timedelta(days=8), (), timedelta(hours=2)),
    ("expired", "previewed", timedelta(hours=30), (), -timedelta(hours=6)),
    (
        "queued",
        "previewed",
        timedelta(hours=30),
        (("confirm", "", timedelta(minutes=1)),),
        -timedelta(hours=6),
    ),
    (
        "stalled",
        "previewed",
        timedelta(days=9),
        (("confirm", "", timedelta(days=8)),),
        -timedelta(days=8),
    ),
    (
        "cancelled",
        "previewed",
        timedelta(minutes=5),
        (("cancel", "", timedelta(minutes=1)),),
        timedelta(hours=2),
    ),
    ("done", "done", timedelta(minutes=5), (), timedelta(0)),
    (
        "undo_queued",
        "done",
        timedelta(minutes=5),
        (("undo", "", timedelta(minutes=1)),),
        timedelta(0),
    ),
    ("undoing", "undoing", timedelta(minutes=5), (), timedelta(0)),
    ("paused_v9", "paused_v9", timedelta(minutes=5), (), timedelta(0)),
    ("stalled", "paused_v9", timedelta(days=8), (), timedelta(0)),
    (
        "paused_v9",
        "paused_v9",
        timedelta(minutes=5),
        (("cancel", "source_removed", timedelta(minutes=1)),),
        timedelta(0),
    ),
    # Derived states no build stores, read back as they are.
    ("queued", "queued", timedelta(minutes=5), (), timedelta(0)),
    ("stalled", "queued", timedelta(days=8), (), timedelta(0)),
    (
        "cancelling",
        "cancelling",
        timedelta(minutes=5),
        (("cancel", "source_removed", timedelta(minutes=1)),),
        timedelta(0),
    ),
    ("stalled", "stalled", timedelta(minutes=5), (), timedelta(0)),
    ("expired", "expired", timedelta(minutes=5), (), timedelta(0)),
]


async def test_the_part_hold_holds_what_the_state_rule_holds_and_the_sweep_spares_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.knowledge.domain import archive_jobs
    from server.knowledge.store import archive_imports, blobs

    ch = _ch()
    await ch.connect()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    org = unique_org("archive-hold")
    shas: dict[str, str] = {}
    states: dict[str, str] = {}
    for n, (effective, state, moved, decisions, expires) in enumerate(_HOLD_CASES):
        sha = _sha(100 + n)
        job_id = await _job(org, state, moved=moved, parts=(sha,), expires_at=_now() + expires)
        for kind, reason, ago in decisions:
            await _decide(org, job_id, kind, ago=ago, reason=reason)
        shas[job_id], states[job_id] = sha, effective
    # A running job of another namespace holds nothing here.
    await _job(org, "running", ns="other", parts=(_sha(99),))

    now = datetime.now(UTC)
    views = await archive_imports.jobs_of(org, NS, SRC, limit=len(_HOLD_CASES))
    assert len(views) == len(_HOLD_CASES)
    want = {
        shas[v.job.job_id]
        for v in views
        if archive_jobs.holds_parts(archive_jobs.effective_state(v, now))
    }
    assert {v.job.job_id: archive_jobs.effective_state(v, now) for v in views} == states
    held = {
        str(r["sha"])
        for r in await ch.query_all(archive_imports.ARCHIVE_HELD_SQL, params={"org": org, "ns": NS})
    }
    assert held == want, sorted(states[j] for j, sha in shas.items() if sha in held ^ want)

    # The sweep: every part is an original nothing else names, written long ago.
    old = datetime.now(UTC) - timedelta(days=2)
    await ch.insert(
        "loom.document_blobs",
        [
            {"org": org, "namespace": NS, "sha256": s, "data": "", "size": 0, "created_at": old}
            for s in shas.values()
        ],
    )
    assert await blobs.needed(org, NS, list(shas.values())) == want
    swept = await blobs.unreferenced(org, NS, 60, 100, after="")
    assert set(swept.shas) == set(shas.values()) - want


@pytest.mark.destructive
async def test_a_namespace_erasure_deletes_its_jobs_and_a_user_erasure_blanks_their_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.ch import own_write_reads
    from server.erasure.store import steps_archive_imports as steps
    from server.erasure.store.predicates import label_actors
    from server.knowledge.domain import archive_jobs
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-erasure")
    async with versions_kept(org, archive_imports.TABLE):
        confirmed = await _job(org, "previewed", expires_at=_now() - timedelta(hours=1))
        await _decide(org, confirmed, "confirm", ago=timedelta(minutes=3))
        # A second version of the same decision: the older one is not merged away yet.
        await _decide(org, confirmed, "confirm", ago=timedelta(minutes=3))
        # Her undo dry run that Bob's later one replaced still names her until a merge.
        await _decide(org, confirmed, "undo_preview", ago=timedelta(minutes=2))
        await _decide(org, confirmed, "undo_preview", by=BOB)
        undo_at = _now() - timedelta(minutes=10)
        undone = await _job(org, "undone", checkpoint=f'{{"undo_of": "{undo_at.isoformat()}"}}')
        await _decide(org, undone, "undo", at=undo_at)
        await _decide(org, undone, "preview", by=BOB)
        # Her decisions while the step runs: a cancel just before its rewrite is blanked with
        # the rest; a cancel just after it is the live version of its key and stays whole.
        before, after = await _job(org, "running"), await _job(org, "running")
        rewrite = steps.rewrite_live_rows

        async def racing(*args: Any) -> int:
            await _decide(org, before, "cancel")
            n = await rewrite(*args)
            await _decide(org, after, "cancel")
            return n

        monkeypatch.setattr(steps, "rewrite_live_rows", racing)

        erased = await steps.blank_by_user(org, [ALICE])
    # Her three live rows rewritten, then the five older versions naming her deleted: both
    # confirms, the dry run Bob replaced, and the first versions of her undo and her cancel.
    assert erased == 8
    now = datetime.now(UTC)
    first = await archive_imports.job(org, NS, SRC, confirmed)
    assert first is not None and first.decisions["confirm"].decided_by == ""
    assert first.decisions["undo_preview"].decided_by == BOB
    assert archive_jobs.effective_state(first, now) == "queued"
    second = await archive_imports.job(org, NS, SRC, undone)
    assert second is not None and archive_jobs.effective_state(second, now) == "undone"
    assert second.decisions["undo"].created_at == undo_at
    assert second.decisions["preview"].decided_by == BOB
    cancelled = await archive_imports.job(org, NS, SRC, before)
    assert cancelled is not None and cancelled.decisions["cancel"].decided_by == ""
    with own_write_reads():
        left = await ch.query_all(
            f"SELECT job_id, row_kind FROM {archive_imports.TABLE} "
            "WHERE org = {org:String} AND decided_by IN {actors:Array(String)}",
            params={"org": org, "actors": label_actors([ALICE])},
        )
    # No version, merged or not, names her but the decision she made after the rewrite.
    assert [(r["job_id"], r["row_kind"]) for r in left] == [(after, "cancel")]

    await _job(org, "running", ns="other")
    assert await steps.delete_by_namespace(org, NS) > 0
    assert await archive_imports.jobs_of(org, NS, SRC) == []
    assert len(await archive_imports.jobs_of(org, "other", SRC)) == 1
