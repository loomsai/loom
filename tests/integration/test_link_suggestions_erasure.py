"""The suggestion tables are erased with their namespace, the session, either end's user,
the person who decided a suggestion and the writers of its capture, on a real ClickHouse:
each case runs the saga's `link_suggestions.delete` step for its scope and then the
scope's census, which counts 0. A suggestion goes with every version of it, so no older
pending version, its reason and quote included, is served again."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Sequence
from datetime import timedelta
from typing import Any

import pytest

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import saga_steps
from server.erasure.app.saga import begin_erasure, run_saga
from server.erasure.store import census
from server.memory.domain import link_suggestions as domain
from server.memory.store import link_suggestions as store
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.unit.test_link_suggestions_store import job_row, suggestion

ANA = "ana@example.test"
BO = "bo@example.test"
STEP = "link_suggestions.delete"
TABLES = (domain.JOBS_TABLE, domain.TABLE, domain.REJECTIONS_TABLE)
# By the clock: an insert drops a row already past its TTL.
NOW = naive_utc_now().replace(microsecond=0)

Rows = Sequence[dict[str, Any]]


@pytest.fixture(autouse=True)
async def _ch() -> AsyncIterator[None]:
    async with stores():
        yield


def _link(org: str, n: int, *, namespace: str = "team", **over: Any) -> dict[str, Any]:
    """The pending link suggestion `n` between two team rows, unless `over` names a user."""
    fp = domain.fingerprint_link(org, namespace, f"k{n}", "depends_on", f"t{n}")
    ends = {"memory_key": f"k{n}", "from_key": f"k{n}", "to_key": f"t{n}", "target_key": f"t{n}"}
    return suggestion(
        org=org, namespace=namespace, fingerprint=fp, suggested_at=NOW, **(ends | over)
    )


def _job(org: str, **over: Any) -> dict[str, Any]:
    return job_row(**({"org": org, "enqueued_at": NOW, "updated_at": NOW} | over))


def _decided(row: dict[str, Any], state: domain.SuggestionState, **over: Any) -> dict[str, Any]:
    at = NOW + timedelta(minutes=1)
    return store.suggestion_version(row, state=state, now=at, decided_at=at, **over)


async def _put(*, jobs: Rows = (), rows: Rows = (), rejections: Rows = ()) -> None:
    # One insert a version, as the pass and the decide op write them.
    for row in rows:
        await store.put_suggestions([row])
    await store.put_jobs(jobs)
    await store.put_rejections(rejections)


@contextlib.asynccontextmanager
async def _versions_kept(org: str) -> AsyncIterator[None]:
    """Merges of the suggestions paused, so every version a write left is still a row when
    the erasure reads them (a merge keeps only a fingerprint's newest). They resume once a
    delete of this org is pending: a paused table never applies the mutation, which by then
    covers every version the erasure read."""
    ch = get_client()
    await ch.execute(f"SYSTEM STOP MERGES {domain.TABLE}")

    async def resume_on_the_delete() -> None:
        while True:
            pending = await ch.query_all(
                "SELECT 1 FROM system.mutations WHERE database || '.' || table = {t:String}"
                " AND NOT is_done AND position(command, {org:String}) > 0 LIMIT 1",
                {"t": domain.TABLE, "org": f"'{org}'"},
            )
            if pending:
                break
            await asyncio.sleep(0.05)
        await ch.execute(f"SYSTEM START MERGES {domain.TABLE}")

    resumer = asyncio.create_task(resume_on_the_delete())
    try:
        yield
    finally:
        resumer.cancel()
        await ch.execute(f"SYSTEM START MERGES {domain.TABLE}")


async def _erase(org: str, scope_type: str, *scope: str) -> None:
    """The saga's step for the scope, then its census over the three tables."""
    steps = {
        "user_id": saga_steps.USER_STEPS,
        "namespace": saga_steps.NAMESPACE_STEPS,
        "session": saga_steps.SESSION_STEPS,
    }
    [step] = [fn for name, fn in steps[scope_type] if name == STEP]
    await step(org, *scope)
    value = scope[0]
    if scope_type == "session":
        value = json.dumps({"namespace": scope[0], "session_id": scope[1]})
    spellings = await saga_steps.census_spellings(org, scope_type, value)
    left = await census.table_residue(org, scope_type, value, spellings=spellings)
    assert {t: left[t] for t in TABLES} == dict.fromkeys(TABLES, 0)


async def _versions(org: str, table: str) -> list[dict[str, Any]]:
    """Every stored version, without FINAL."""
    return list(
        await get_client().query_all(
            f"SELECT * FROM {table} WHERE org = {{org:String}}", params={"org": org}
        )
    )


def _fps(rows: Rows) -> set[str]:
    return {hash_text(r["fingerprint"]) for r in rows}


async def test_user_erasure_removes_rows_of_either_end() -> None:
    org = unique_org("sugg-erase-user")
    by_end = _link(org, 1, user_id=ANA)
    by_target = _link(org, 2, target_user_id=ANA)
    kept = _link(org, 3, user_id=BO, target_user_id=BO)
    jobs = [_job(org, capture_id="ana", user_id=ANA), _job(org, capture_id="bo", user_id=BO)]
    await _put(rows=[by_end, by_target, kept], jobs=jobs)
    await _erase(org, "user_id", ANA)
    assert _fps(await _versions(org, domain.TABLE)) == {kept["fingerprint"]}
    assert [r["capture_id"] for r in await _versions(org, domain.JOBS_TABLE)] == ["bo"]


async def test_user_erasure_removes_rejections_of_either_end() -> None:
    org = unique_org("sugg-erase-rej")
    rows = [
        _link(org, 1, user_id=ANA),
        _link(org, 2, target_user_id=ANA),
        _link(org, 3, user_id=BO),
    ]
    await _put(rejections=[store.rejection_row(r, now=NOW) for r in rows])
    await _erase(org, "user_id", ANA)
    assert _fps(await _versions(org, domain.REJECTIONS_TABLE)) == {rows[2]["fingerprint"]}


async def test_namespace_erasure_removes_the_three_tables() -> None:
    org = unique_org("sugg-erase-ns")
    team, other = _link(org, 1), _link(org, 1, namespace="other")
    await _put(
        rows=[team, other],
        jobs=[_job(org), _job(org, namespace="other")],
        rejections=[store.rejection_row(team, now=NOW), store.rejection_row(other, now=NOW)],
    )
    await _erase(org, "namespace", "team")
    for table in TABLES:
        assert {r["namespace"] for r in await _versions(org, table)} == {"other"}, table


async def test_session_erasure_removes_the_session_rows_only() -> None:
    org = unique_org("sugg-erase-sess")
    erased, kept = _link(org, 1, session_id="S"), _link(org, 2, session_id="T")
    await _put(
        rows=[erased, kept],
        jobs=[_job(org, session_id="S", capture_id="c-S"), _job(org, session_id="T")],
        rejections=[store.rejection_row(erased, now=NOW), store.rejection_row(kept, now=NOW)],
    )
    await _erase(org, "session", "team", "S")
    for table in TABLES:
        assert {r["session_id"] for r in await _versions(org, table)} == {"T"}, table


async def test_erasing_the_decider_removes_their_note_and_label() -> None:
    org = unique_org("sugg-erase-decider")
    pending = _link(org, 1)
    rejected = _decided(
        pending, "rejected", decided_by="human:Ana@Example.test", decision_note="wrong key"
    )
    await _put(rows=[pending, rejected], rejections=[store.rejection_row(pending, now=NOW)])
    await _erase(org, "user_id", ANA)
    assert await _versions(org, domain.TABLE) == []
    # The refusal holds: its row names no person and holds no text.
    assert _fps(await _versions(org, domain.REJECTIONS_TABLE)) == {pending["fingerprint"]}


async def test_erasing_a_capture_writer_removes_suggestions_naming_them() -> None:
    org = unique_org("sugg-erase-writer")
    theirs = _link(org, 1, owners=[f"process:{ANA}", f"process:{BO}"])
    others = _link(org, 2, owners=[f"process:{BO}"])
    jobs = [
        _job(org, capture_id="ana", owner=f"human:user:{ANA}"),
        _job(org, capture_id="bo", owner=f"human:user:{BO}", enqueued_by=f"human:user:{BO}"),
    ]
    await _put(rows=[theirs, others], jobs=jobs)
    await _erase(org, "user_id", ANA)
    assert _fps(await _versions(org, domain.TABLE)) == {others["fingerprint"]}
    assert [r["capture_id"] for r in await _versions(org, domain.JOBS_TABLE)] == ["bo"]


@pytest.mark.destructive
async def test_erasing_the_decider_brings_no_pending_version_back() -> None:
    """The decided version alone names the decider: deleting only it would let FINAL
    serve the pending version under it again, its reason and quote included."""
    org = unique_org("sugg-erase-final")
    pending = _link(org, 1, owners=[f"process:{BO}"])
    rejected = _decided(pending, "rejected", decided_by="human:Ana@Example.test")
    async with _versions_kept(org):
        await _put(rows=[pending, rejected], rejections=[store.rejection_row(pending, now=NOW)])
        assert len(await _versions(org, domain.TABLE)) == 2
        await _erase(org, "user_id", ANA)
    assert await store.by_fingerprints(org, "team", [pending["fingerprint"]]) == {}
    assert await store.pending_page(org, "team", now=NOW) == []
    assert await store.pending_count(org, "team", now=NOW) == 0
    assert _fps(await _versions(org, domain.REJECTIONS_TABLE)) == {pending["fingerprint"]}


@pytest.mark.destructive
async def test_an_owner_only_in_an_older_version_is_erased() -> None:
    org = unique_org("sugg-erase-owner")
    first = _link(org, 1, owners=[f"process:{ANA}"])
    writers = [f"process:w{n}@example.test" for n in range(20)]
    refreshed = store.suggestion_version(first, state="pending", now=NOW, owners=writers)
    async with _versions_kept(org):
        await _put(rows=[first, refreshed])
        assert len(await _versions(org, domain.TABLE)) == 2
        await _erase(org, "user_id", ANA)
    assert await _versions(org, domain.TABLE) == []


@pytest.mark.destructive
async def test_session_erasure_deletes_every_version_of_a_suggestion() -> None:
    org = unique_org("sugg-erase-versions")
    first = _link(org, 1, session_id="T")
    refreshed = store.suggestion_version(first, state="pending", now=NOW, session_id="S")
    rejected = _decided(refreshed, "rejected", decided_by=f"human:{BO}")
    async with _versions_kept(org):
        await _put(rows=[first, refreshed, rejected])
        assert len(await _versions(org, domain.TABLE)) == 3
        await _erase(org, "session", "team", "S")
    assert await _versions(org, domain.TABLE) == []


async def test_a_user_saga_completes_with_no_suggestion_left() -> None:
    """The whole saga, its residue check included, over a user named at each column the
    step reads."""
    org = unique_org("sugg-erase-saga")
    rows = [
        _link(org, 1, user_id=ANA),
        _link(org, 2, target_user_id=ANA),
        _decided(_link(org, 3), "accepted", decided_by=f"human:{ANA}"),
        _link(org, 4, owners=[f"process:{ANA}"]),
    ]
    await _put(
        rows=rows,
        jobs=[_job(org, enqueued_by=f"human:user:{ANA}")],
        rejections=[store.rejection_row(rows[0], now=NOW)],
    )
    request, ledger, erasure_id, now = await begin_erasure(
        ErasureRequestInput(org=org, scope_type="user_id", scope_value=ANA, requester="it")
    )
    out = await run_saga(
        input=request,
        row=ledger,
        erasure_id=erasure_id,
        requested_at=now,
        previously_completed=set(),
    )
    assert out.status == "completed", out.residue
    assert STEP in {s.step for s in out.steps}
    for table in TABLES:
        assert await _versions(org, table) == [], table
