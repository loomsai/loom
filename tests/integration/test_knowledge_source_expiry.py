"""The copy age bound of a source assigned to a worker subject, against ClickHouse and the
server: an expired source loses the copies its sync wrote and nothing else, stays active,
and its worker's next turn imports them again; and what the retirement pass counted is
stored on its status row and read from the status route, the CLI and the source list."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest

from tests.integration._eventually import within_cache_life
from tests.integration._resources import unique_org
from tests.integration._source_states import rewrite_detail
from tests.integration.test_assigned_source_ch import _aged, _row
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    POLL,
    WORKER,
    _assigned,
    _claimed,
    _post,
    _shown,
    _upload,
)

RETIRE = "knowledge_source_retire"
KEYS = ("expired_silent", "expired_waiting", "silent_over_day")
# Every status row written here is a pass run outside the supervisor. Any other row would hold
# later tests' erasures (`server/code/app/index/erasing.py`, `_pass_begun_before`).
TRIGGER = "manual"


@contextlib.contextmanager
def _pass_over(entry: Any) -> Any:
    """A pass of the retirement worker over `entry`'s org alone: the copy age scan starts
    at the org and reads only its sources, and the queue answers only `entry`. Both are
    shared with every other test's sources and entries."""
    from server.knowledge.app import source_retirements as cleanup
    from server.workers import pass_context

    queued = cleanup.queue.page
    assigned = cleanup.store.assigned_sources_page

    async def own_entry(after: Any) -> list[dict[str, Any]]:
        return [row for row in await queued(after) if row["state_key"] == entry.key]

    async def own_sources(after: Any) -> list[Any]:
        return [row for row in await assigned(after) if row.org == entry.org]

    org_hash = hashlib.sha256(entry.org.encode()).hexdigest().upper()
    with (
        pass_context.ensure_pass(cleanup.WORKER) as ctx,
        mock.patch.object(cleanup.queue, "page", own_entry),
        mock.patch.object(cleanup.store, "assigned_sources_page", own_sources),
    ):
        ctx.resume_cursor = json.dumps([entry.key, json.dumps([org_hash, "", ""])])
        yield ctx


@pytest.mark.asyncio
async def test_an_expired_source_loses_its_copies_and_imports_again(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy of a source not verified within the bound is still found by
    `knowledge.search`, when a document outside the source's key range or a member's own
    document inside it is tombstoned, or when the source's next turn is not a full one."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.store import source_retirements as queue
    from server.settings import settings

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "assigned-expiry"
    )
    at = {"org": org, "namespace": HOME}
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")

    # Two copies as a turn uploads them, ended without an error.
    turn = _claimed(control_plane_url, worker, org)
    source_id = turn["source"]["source_id"]
    mine = {**at, "name": "notes", "claim": turn["claim"]}
    copies = []
    for n in (1, 2):
        text = f"Balloon ballast ledger, part {n}. " + "Weigh the sandbags at dawn. " * 6
        put = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**mine, **_upload(f"page-{n}", text)},
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        copies.append(put.json()["source_uri"])
    done = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {**mine, "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200, done.text[:300]
    sync = _shown(control_plane_url, member, org)
    assert sync["verified_at"] and sync["copies_expired_at"] == ""

    # A member's own documents: one at an address inside the source's key range, one
    # outside it.
    inside = copies[0].rsplit(":", 1)[0] + ":" + hashlib.sha256(b"members-own").hexdigest()
    outside = "ledgers/ballast.md"
    for uri in (inside, outside):
        body = {"source_uri": uri, "content": "A balloon ballast ledger of my own."}
        added = _post(control_plane_url, writer, "knowledge.add", {**at, **body})
        assert added.status_code == 200, added.text[:300]

    def hits() -> set[str]:
        query = {**at, "query": "balloon ballast ledger", "top_k": 10}
        found = _post(control_plane_url, member, "knowledge.search", query)
        assert found.status_code == 200, found.text[:300]
        return {hit["source_uri"] for hit in found.json()["results"]}

    def held(uri: str) -> bool:
        got = _post(control_plane_url, member, "knowledge.get", {**at, "source_uri": uri})
        assert got.status_code == 200, got.text[:300]
        return bool(got.json()["found"])

    def live() -> list[str]:
        rows = ch_client.query(
            "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND superseded_at IS NULL ORDER BY source_uri",
            parameters={"org": org, "ns": HOME},
        ).result_rows
        return [row[0] for row in rows]

    def state() -> dict[str, Any]:
        (row,) = ch_client.query(
            "SELECT state_value, detail FROM loom.code_index_state FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
            parameters={"org": org, "ns": HOME, "key": "knowledge_source:notes"},
        ).result_rows
        return {"state_value": row[0], "detail": json.loads(row[1])}

    def verified(ago: timedelta) -> None:
        """The source's state as left by a worker whose last turn ended `ago`."""
        stored = state()
        at_time = (datetime.now(UTC) - ago).replace(microsecond=0).isoformat()
        detail = {**stored["detail"], "verified_at": at_time, "turn_ended_at": at_time}
        ch_client.insert(
            "loom.code_index_state",
            [[org, HOME, "knowledge_source:notes", stored["state_value"], json.dumps(detail)]],
            column_names=["org", "namespace", "state_key", "state_value", "detail"],
        )

    entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME, queue.EXPIRED)
    bound = timedelta(seconds=int(settings.knowledge_source_worker_copy_max_age_seconds))
    ch = get_client()
    try:
        await ch.connect()
        # Verified an hour ago, every copy is served.
        verified(timedelta(hours=1))
        assert {*copies, inside, outside} <= hits() and all(held(uri) for uri in copies)

        # An hour inside the copy age bound a pass queues nothing and every copy is
        # stored; past the withhold bound search finds none of them, nor the member's
        # document at an address of the source.
        verified(bound - timedelta(hours=1))
        with _pass_over(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        assert await within_cache_life(lambda: hits() == {outside})
        assert live() == sorted([*copies, inside, outside])
        assert state()["detail"]["last_full_at"]

        # Past the copy age bound the pass queues the entry and retires the copies the
        # sync wrote. The member's document at an address of the source is stored and
        # not found while nobody has verified the source.
        verified(bound + timedelta(hours=1))
        with _pass_over(entry):
            await cleanup.run_once()
        assert await queue.pending(entry)
        assert await within_cache_life(lambda: hits() == {outside})
        assert not any(held(uri) for uri in copies)
        assert live() == sorted([inside, outside])

        # The source stays registered and says when its copies went; no turn starts
        # while the entry waits for an upload still in flight.
        sync = _shown(control_plane_url, member, org)
        assert sync["copies_expired_at"] and sync["status"] == "ok"
        assert state()["detail"]["last_full_at"] == ""
        claim = {"org": org, **POLL}
        waits = _post(control_plane_url, worker, "knowledge.source.worker.claim", claim)
        assert waits.status_code == 200 and waits.json()["status"] == "none", waits.text[:300]

        # Past the entry's age the worker clears it; the next turn lists everything and
        # counts no copy against the cap, and what it uploads is found again, with the
        # member's document, once the turn ends without an error.
        await queue.write(_aged(entry), pending=True)
        with _pass_over(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        again = _claimed(control_plane_url, worker, org)
        assert (again["source"]["full"], again["source"]["remaining_documents"]) == (True, 2000)
        text = "Balloon ballast ledger, part 1. " + "Weigh the sandbags at dawn. " * 6
        put = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**at, "name": "notes", "claim": again["claim"], **_upload("page-1", text)},
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        assert put.json()["source_uri"] == copies[0]
        assert await within_cache_life(lambda: hits() == {outside})
        ended = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.commit",
            {**at, "name": "notes", "claim": again["claim"], "seq": 1, "done": True}
            | {"listing": "complete"},
        )
        assert ended.status_code == 200, ended.text[:300]
        assert await within_cache_life(lambda: hits() == {copies[0], inside, outside})
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


# -- what the pass counted, stored and read -------------------------------------------


@pytest.fixture
async def connected() -> Any:
    """This process's ClickHouse client, connected for a pass run in the test."""
    from server.core import pg
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield ch
    await ch.disconnect()
    if pg.enabled():
        await pg.close_pool()


def _bound() -> timedelta:
    from server.settings import settings

    return timedelta(seconds=int(settings.knowledge_source_worker_copy_max_age_seconds))


def _host(mint_test_token: Any, org: str) -> str:
    return str(mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST))


def _assign(base: str, host: str, org: str, name: str, **fields: Any) -> None:
    """Assign the source `name` in the org's agent home, as `_assigned` assigns `notes`."""
    body = {
        "org": org,
        "namespace": HOME,
        "name": name,
        "worker_subject": WORKER,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-1"}, {"id": "page-2"}],
        **fields,
    }
    made = _post(base, host, "knowledge.source.worker_assign", body)
    assert made.status_code == 200, made.text[:300]


def _imported(base: str, worker: str, org: str, names: set[str]) -> dict[str, str]:
    """One copy of each source of `names`, uploaded by a turn that ended without an
    error: the sources' ids by name."""
    ids: dict[str, str] = {}
    for _ in names:
        turn = _claimed(base, worker, org)
        name = turn["source"]["name"]
        mine = {"org": org, "namespace": HOME, "name": name, "claim": turn["claim"]}
        text = f"Kiln firing log of {name}. " + "Stack the shelves before dusk. " * 6
        put = _post(
            base, worker, "knowledge.source.worker.put", {**mine, **_upload("page-1", text)}
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        done = _post(
            base,
            worker,
            "knowledge.source.worker.commit",
            {**mine, "seq": 1, "done": True, "listing": "complete"},
        )
        assert done.status_code == 200, done.text[:300]
        ids[name] = turn["source"]["source_id"]
    assert set(ids) == names
    return ids


def _left(ch_client: Any, org: str, name: str, status: str, ago: timedelta, **more: Any) -> None:
    """The sync state of the source `name` as a worker left it whose last turn ended
    `status` and that last verified the source `ago` ago."""
    at = (datetime.now(UTC) - ago).replace(microsecond=0).isoformat()
    rewrite_detail(
        ch_client,
        org,
        HOME,
        name,
        lambda stored: {
            **stored,
            "status": status,
            "verified_at": at,
            "turn_ended_at": at,
            **more,
        },
    )


def _listed(base: str, token: str, org: str, namespace: str = HOME) -> dict[str, Any]:
    listed = _post(base, token, "knowledge.source.list", {"org": org, "namespace": namespace})
    assert listed.status_code == 200, listed.text[:300]
    return dict(listed.json())


def _entry(org: str, name: str = "notes", source_id: str = "") -> Any:
    """The queue entry a pass over `org` is narrowed to (`_pass_over`)."""
    from server.knowledge.store import source_retirements as queue

    return queue.Retirement(org, HOME, name, source_id, "mcp", HOME, queue.EXPIRED)


async def _recorded_pass(entry: Any, label: str) -> dict[str, int]:
    """One pass over `entry`'s org, its status row queued as the supervisor queues it,
    under the instance label `label`, with the trigger `TRIGGER`, and flushed: the counts
    the pass declared."""
    from server.knowledge.app import source_retirements as cleanup
    from server.workers import status_store, supervisor

    stamps = {"instance_label": label, "instance": "", "build_commit": ""}
    with _pass_over(entry) as ctx:
        try:
            await cleanup.run_once()
        finally:
            with mock.patch.object(status_store, "_stamps", lambda: stamps):
                supervisor._record_status_row(
                    cleanup.WORKER,
                    started=time.monotonic(),
                    success=True,
                    partial=ctx,
                    state=supervisor.LoopState(trigger=TRIGGER),
                )
    await status_store.drain()
    return dict(ctx.public_counts)


def _stored(ch_client: Any, label: str, worker: str = RETIRE) -> list[dict[str, Any]]:
    """The status rows of `worker` under `label`, oldest first."""
    found = ch_client.query(
        "SELECT detail, status, trigger, error, pass_started = pass_finished AS no_duration, "
        "items_done + rows_written + statements + read_bytes AS work "
        "FROM loom.worker_status WHERE worker = {worker:String} "
        "AND instance_label = {label:String} ORDER BY version",
        parameters={"worker": worker, "label": label},
    )
    return [dict(zip(found.column_names, row, strict=True)) for row in found.result_rows]


def _label() -> str:
    return f"it:expiry-counts:{uuid.uuid4().hex[:12]}"


def _ok_row(
    worker: str, started: datetime, finished: datetime | None = None, **fields: Any
) -> dict[str, Any]:
    """A stored pass of `worker` that went ok, with `TRIGGER`."""
    from server.workers import status_store

    return status_store.build_row(
        worker,
        status="ok",
        started=started,
        finished=finished or started,
        trigger=TRIGGER,
        **fields,
    )


def _status(base: str) -> dict[str, Any]:
    """The retirement worker's entry of the status route."""
    answer = httpx.get(f"{base}/v1/admin/workers.status", timeout=30.0)
    assert answer.status_code == 200, answer.text[:300]
    return dict(answer.json()["workers"][RETIRE])


async def test_a_pass_records_its_three_counts_on_its_status_row(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,
) -> None:
    """Fails when the flushed row of a pass misses a count, files a paused source's
    expiry under the stopped workers, counts a paused or an expired source as silent,
    carries anything but the code and the three counts, or is not marked `manual`."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "expiry-row")
    host = _host(mint_test_token, org)
    for name in ("paused-notes", "quiet-notes"):
        _assign(base, host, org, name)
    ids = _imported(base, worker, org, {"notes", "paused-notes", "quiet-notes"})
    _assign(base, host, org, "paused-notes", paused=True)
    _left(ch_client, org, "notes", "ok", _bound() + timedelta(hours=1))
    _left(ch_client, org, "paused-notes", "ok", _bound() + timedelta(hours=1))
    _left(ch_client, org, "quiet-notes", "ok", timedelta(days=2))

    label = _label()
    counted = await _recorded_pass(_entry(org, "notes", ids["notes"]), label)
    expected = {"expired_silent": 1, "expired_waiting": 1, "silent_over_day": 1}
    assert counted == expected
    (row,) = _stored(ch_client, label)
    assert json.loads(row["detail"]) == {"code": "ok", **expected}
    found = (row["status"], row["trigger"], row["error"], row["no_duration"], row["work"])
    assert found == ("ok", TRIGGER, "", 1, 0)
    # The list answers the same sources: two lost their copies, one is silent.
    listed = _listed(base, worker, org)
    assert listed["copy_counts"] == {
        "expired_sources_week": 2,
        "silent_sources": 1,
        "withheld_sources": 1,
    }
    assert {s["name"] for s in listed["sources"] if s["sync"]["silent"]} == {"quiet-notes"}


async def test_the_admin_status_answers_the_newest_counts_and_the_28_day_reading(
    control_plane_url: str, connected: Any
) -> None:
    """Fails when a pass older than 28 days is counted, a pass inside them is not, the
    reading's maximum is below a counted pass's, or the route's `counts` are not those
    of the newest stored pass. Asserted as the difference the fixture rows make: the
    server under test may run the worker and write rows of its own."""
    from server.workers import status_store

    def reading() -> dict[str, Any]:
        found = _status(control_plane_url).get("counts_28d")
        return found or {"silent_over_day_max": 0, "passes": 0, **dict.fromkeys(KEYS[:2], 0)}

    before = reading()
    label, now = _label(), datetime.now(UTC).replace(microsecond=0)
    fixture = {  # days back: the three counts, in KEYS order
        0: (1, 2, 3),
        1: (2, 0, 5),
        10: (0, 1, 7),
        27: (4, 4, 1),
        29: (1_000_000, 1_000_000, 4_000_000_000),
    }
    # The same passes under a worker name of the test's own, which no server writes.
    twin = f"counts_fixture_{uuid.uuid4().hex[:12]}"
    stamps = {"instance_label": label, "instance": "", "build_commit": ""}
    rows = []
    for name in (RETIRE, twin):
        for days, counts in fixture.items():
            at = now - timedelta(days=days, minutes=1 if days else 0)
            named = dict(zip(KEYS, counts, strict=True))
            detail = status_store.detail_text({"code": "ok", **named})
            rows.append(_ok_row(name, at, stamps=stamps, detail=detail))
        # A row of a build that records no counts, inside the window: no counted pass.
        rows.append(_ok_row(name, now - timedelta(days=3), stamps=stamps))
    await connected.insert(status_store.TABLE, rows)

    entry = _status(control_plane_url)
    after = entry["counts_28d"]
    inside = [counts for days, counts in fixture.items() if days < 28]
    grew = {key: after[key] - before[key] for key in ("expired_silent", "expired_waiting")}
    # At least the fixture's, and never the 29-day row's million.
    assert sum(c[0] for c in inside) <= grew["expired_silent"] < 1_000_000
    assert sum(c[1] for c in inside) <= grew["expired_waiting"] < 1_000_000
    assert len(inside) <= after["passes"] - before["passes"] < len(inside) + 1_000
    assert max(c[2] for c in inside) <= after["silent_over_day_max"] < 4_000_000_000
    assert after["days"] == 28
    first = datetime.fromisoformat(after["first_pass_at"])
    assert now - timedelta(days=28) <= first <= now - timedelta(days=27)
    # The newest stored pass is the fixture's of this moment, unless the server's own
    # worker finished one since.
    assert set(entry["counts"]) == set(KEYS)
    if entry.get("reporting_from") == label:
        assert entry["counts"] == dict(zip(KEYS, fixture[0], strict=True))
    # Over the twin's rows alone the reading is exact: four counted passes, the row
    # without counts and the 29-day row left out.
    exact = await status_store.counts_reading(twin)
    oldest = now - timedelta(days=27, minutes=1)
    assert exact == {
        "silent_over_day_max": 7,
        "expired_silent": 7,
        "expired_waiting": 7,
        "passes": 4,
        "days": 28,
        "first_pass_at": oldest.isoformat(),
    }
    assert (await status_store.counts_reading(f"{twin}_never_ran"))["passes"] == 0


async def test_the_counts_are_readable_after_a_server_restart(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,
    tmp_path: Path,
) -> None:
    """Fails when the counts of a pass are answered from the memory of the process that
    ran it: the pass runs in this process and its row is flushed, and the server under
    test, which never ran it (as a restarted server never did), answers them on the
    status route, through `loom workers status` and in the source list."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "expiry-restart")
    _left(ch_client, org, "notes", "ok", timedelta(days=2))
    label = _label()
    counted = await _recorded_pass(_entry(org), label)
    assert counted == {"expired_silent": 0, "expired_waiting": 0, "silent_over_day": 1}

    entry = _status(base)
    assert set(entry["counts"]) == set(KEYS) and entry["counts_28d"]["passes"] >= 1
    assert entry["counts_28d"]["silent_over_day_max"] >= 1
    mine = entry.get("reporting_from") == label
    if mine:  # unless the server's own worker finished a pass since
        assert entry["counts"] == counted and entry["source"] == "store"
    assert _listed(base, worker, org)["copy_counts"]["silent_sources"] == 1

    env = {k: v for k, v in os.environ.items() if k not in ("LOOM_API_KEY", "LOOM_CLIENT_ID")}
    ran = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "server.cli", "workers", "status", "--worker", RETIRE]
        + ["--server-url", base],
        env={**env, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr[-600:]
    lines = [line.strip() for line in ran.stdout.splitlines()]
    assert lines[0].startswith(f"{RETIRE}: ") and len(lines) == 3, ran.stdout
    assert lines[1].startswith("last pass: ") and lines[2].startswith("last 28 days: at most ")
    if mine:
        assert lines[1] == (
            "last pass: 0 expired (worker stopped), 0 expired (waiting for a person), "
            "1 not verified for over a day"
        )


async def test_the_pass_and_the_list_count_the_same_sources_as_silent(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,
) -> None:
    """Fails when the pass and the source list disagree on which sources are silent: a
    paused one, one whose last turn failed, one verified within the day and one past
    the bound are not; one that ended ok or importing over a day ago is."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "expiry-silent")
    host = _host(mint_test_token, org)
    two_days = timedelta(days=2)
    sources = {
        "notes": ("ok", two_days, {}),
        "listing": ("importing", two_days, {}),
        "parked": ("ok", two_days, {"paused": True}),
        "broken": ("failed", two_days, {}),
        "fresh": ("ok", timedelta(hours=1), {}),
        "stale": ("ok", _bound() + timedelta(hours=1), {}),  # holds no copy: not expired
    }
    for name, (status, ago, fields) in sources.items():
        if name != "notes":
            _assign(base, host, org, name, **fields)
        _left(ch_client, org, name, status, ago)

    with _pass_over(_entry(org)) as ctx:
        from server.knowledge.app import source_retirements as cleanup

        await cleanup.run_once()
    assert ctx.public_counts == {"expired_silent": 0, "expired_waiting": 0, "silent_over_day": 2}
    listed = _listed(base, worker, org)
    assert len(listed["sources"]) == len(sources)
    assert {s["name"] for s in listed["sources"] if s["sync"]["silent"]} == {"notes", "listing"}
    assert listed["copy_counts"]["silent_sources"] == ctx.public_counts["silent_over_day"]
    inspected = _post(
        base, worker, "knowledge.source.inspect", {"org": org, "namespace": HOME, "name": "listing"}
    )
    assert inspected.status_code == 200 and inspected.json()["sync"]["silent"] is True


def test_the_list_counts_sources_whose_copies_expired_this_week(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source whose copies expired eight days ago is counted in the week,
    or one of six days ago is not."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "expiry-week")
    _assign(base, _host(mint_test_token, org), org, "older")
    now = datetime.now(UTC).replace(microsecond=0)
    for name, days in (("notes", 6), ("older", 8)):
        at = (now - timedelta(days=days)).isoformat()
        _left(ch_client, org, name, "ok", timedelta(hours=1), copies_expired_at=at)
    counts = _listed(base, worker, org)["copy_counts"]
    assert counts == {"expired_sources_week": 1, "silent_sources": 0, "withheld_sources": 0}


async def test_an_owner_only_source_is_never_counted(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,
) -> None:
    """Fails when a source worker's registration, whose copies only its owner reads, is
    counted by the pass or by the list: its sync state would be silent and expired this
    week were it an assigned source, as the one beside it shows."""
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.domain.mcp_identity import ResourceIdentity
    from server.knowledge.domain.mcp_worker_source import (
        WORKER_SOURCE_VERSION,
        WorkerSourceConfig,
        encode_worker_source,
    )
    from server.knowledge.store import sources as store

    org = worker_source_org(unique_org("expiry-owner-only"))
    assigned = dataclasses.replace(_row(org, "11111111-2222-4333-8444-666666666666"), name="seen")
    await store.insert_assigned_source(assigned)
    config = WorkerSourceConfig(
        version=WORKER_SOURCE_VERSION,
        worker_id=uuid.UUID(int=3),
        profile_digest=DIGEST,
        approval_generation=1,
        owner_connection_id=uuid.UUID(int=4),
        owner_connection_generation=1,
        selection_generation=1,
        mode="snapshot",
        reader_policy="owner_only",
    )
    private = encode_worker_source(
        org=org,
        namespace=HOME,
        name="notes",
        source_id=uuid.uuid4(),
        owner="vera",
        config=config,
        selection=(ResourceIdentity(type="resource", id="page-1"),),
    )
    await store.insert_worker_registration(private)
    expired = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0).isoformat()
    for name in ("notes", "seen"):
        _left(ch_client, org, name, "ok", timedelta(days=2), copies_expired_at=expired)

    org_hash = hashlib.sha256(org.encode()).hexdigest().upper()
    page = await store.assigned_sources_page((org_hash, "", ""))
    # `_row` assigns its source paused, which the scan reads from the stored config.
    assert [(r.name, r.paused) for r in page if r.org == org] == [("seen", True)]
    with _pass_over(_entry(org)) as ctx:
        await cleanup.run_once()
    assert ctx.public_counts == dict.fromkeys(KEYS, 0)
    reader = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    listed = _listed(control_plane_url, reader, org)
    assert listed["copy_counts"] == {
        "expired_sources_week": 1,
        "silent_sources": 0,
        "withheld_sources": 1,
    }
    assert not any(s["sync"]["silent"] for s in listed["sources"])


def test_a_reader_of_another_namespace_sees_no_count_of_this_one(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the list of one namespace counts a source of another namespace of the
    same org."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "expiry-other")
    expired = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0).isoformat()
    _left(ch_client, org, "notes", "ok", timedelta(days=2), copies_expired_at=expired)
    other = mint_test_token(org=org, namespaces=["other-team"], roles=["viewer"], subject="omar")
    elsewhere = _listed(base, other, org, "other-team")
    assert elsewhere["sources"] == []
    assert elsewhere["copy_counts"] == {
        "expired_sources_week": 0,
        "silent_sources": 0,
        "withheld_sources": 0,
    }
    # The sentinel: the source's own namespace counts it.
    here = _listed(base, worker, org)["copy_counts"]
    assert here == {"expired_sources_week": 1, "silent_sources": 1, "withheld_sources": 1}


async def test_the_route_is_refused_to_a_namespace_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the status route, which answers counts over every org, is served
    without the platform administrator's gate, or that gate admits a namespace's
    administrator, by a flat role or by a token narrowed to namespaces. The gate is
    called as the router calls it, with auth required and the token verified."""
    from fastapi import HTTPException
    from starlette.requests import Request

    from server.auth import bearer
    from server.auth.jwt import AuthInfo
    from server.insights.app import admin_routes
    from server.operations.base import Role
    from server.settings import settings

    paths = {getattr(route, "path", "") for route in admin_routes.admin_router.routes}
    assert "/v1/admin/workers.status" in paths
    gates = [d.dependency for d in admin_routes.admin_router.dependencies]
    assert gates == [admin_routes.require_admin]

    def caller(roles: tuple[Any, ...], **claims: Any) -> Any:
        principal = {"subject": "nadia", "org": "acme", "namespaces": (HOME,), "roles": roles}
        return AuthInfo(**principal, is_service_account=False, **claims)

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    request = Request({"type": "http", "method": "GET", "headers": []})

    async def gate(info: Any) -> Any:
        async def verified(header: Any) -> Any:
            return info

        monkeypatch.setattr(bearer, "verify_bearer_header", verified)
        return await admin_routes.require_admin(request)

    for refused_caller in (
        caller((Role.ADMIN,)),
        caller((Role.ORG_ADMIN,)),
        caller((Role.PLATFORM_ADMIN,), ns_roles={HOME: Role.ADMIN}),
    ):
        with pytest.raises(HTTPException) as refused:
            await gate(refused_caller)
        assert refused.value.status_code == 403
        assert refused.value.detail["code"] == "AUTH_INSUFFICIENT"  # type: ignore[index]
    # The sentinel: the platform administrator on an unscoped token passes.
    admitted = caller((Role.PLATFORM_ADMIN,))
    assert await gate(admitted) is admitted


async def test_the_28_day_reading_over_three_replicas(connected: Any) -> None:
    """Fails when the reading of 28 days of passes by three replicas (8,064 rows at the
    default 900-second interval) takes more than one statement or a second, reads the
    whole table, or miscounts them."""
    from server.core.ch import query_tag
    from server.workers import status_store

    worker, now = f"counts_stress_{uuid.uuid4().hex[:12]}", datetime.now(UTC)
    passes, labels = 28 * 86_400 // 900, ("r1", "r2", "r3")
    rows = []
    for n in range(passes):
        at = now - timedelta(seconds=900 * n + 60)
        for label in labels:
            counts = {"expired_silent": 1, "expired_waiting": 2, "silent_over_day": n % 7}
            rows.append(
                _ok_row(
                    worker,
                    at,
                    stamps={"instance_label": f"it:{label}", "instance": "", "build_commit": ""},
                    detail=status_store.detail_text({"code": "ok", **counts}),
                )
            )
    assert len(rows) == 8_064
    # More rows than an index granule under the next worker name: a statement that
    # read past its worker's key range would read them. Each has its own start, since
    # an insert keeps one row of a sort key.
    beside = [
        _ok_row(f"{worker}_beside", now - timedelta(milliseconds=n), now) for n in range(9_000)
    ]
    for batch in (rows, beside):
        await connected.insert(status_store.TABLE, batch)
    counted = await connected.query_one(f"SELECT count() AS n FROM {status_store.TABLE}")
    total = int(counted["n"])
    stored = await connected.query_one(
        f"SELECT count() AS n FROM {status_store.TABLE} WHERE worker = {{worker:String}}",
        {"worker": f"{worker}_beside"},
    )
    assert int(stored["n"]) == len(beside)
    tag = f"it.counts_reading.{uuid.uuid4().hex[:12]}"
    with query_tag(tag):
        reading = await status_store.counts_reading(worker)
    assert reading == {
        "silent_over_day_max": 6,
        "expired_silent": 8_064,
        "expired_waiting": 16_128,
        "passes": 8_064,
        "days": 28,
        "first_pass_at": reading["first_pass_at"],
    }
    await connected.execute("SYSTEM FLUSH LOGS query_log")
    logged = await connected.query_all(
        "SELECT read_rows, query_duration_ms FROM system.query_log "
        "WHERE type = 'QueryFinish' AND event_date >= yesterday() "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
        params={"tag": tag, "tag_sp": f"{tag} "},
    )
    assert len(logged) == 1, logged
    # The worker's rows and the granules beside them, never the table: the 9,000 rows
    # under the next name are more than a granule, so some of them always stay unread.
    assert len(rows) <= int(logged[0]["read_rows"]) < total
    assert int(logged[0]["query_duration_ms"]) < 1_000


async def test_the_status_store_is_down_during_a_pass(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a status row that cannot be written fails or stops the pass, loses
    its log line or changes the list's counts, or when the next pass's row carries
    anything but its own counts."""
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.store import source_retirements as queue
    from server.workers import status_store

    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "expiry-down")
    _assign(base, _host(mint_test_token, org), org, "quiet-notes")
    ids = _imported(base, worker, org, {"notes", "quiet-notes"})
    _left(ch_client, org, "notes", "ok", _bound() + timedelta(hours=1))
    _left(ch_client, org, "quiet-notes", "ok", timedelta(days=2))
    entry, label = _entry(org, "notes", ids["notes"]), _label()

    class Down:
        async def insert(self, *args: Any, **kwargs: Any) -> None:
            raise OSError("the status table did not answer")

    with (
        mock.patch.object(status_store, "_client", lambda: Down()),
        caplog.at_level(logging.INFO, logger=cleanup.log.name),
    ):
        counted = await _recorded_pass(entry, label)
    assert counted == {"expired_silent": 1, "expired_waiting": 0, "silent_over_day": 1}
    assert await queue.pending(entry)
    line = f"{RETIRE}: expired_silent=1 expired_waiting=0 silent_over_day=1"
    assert line in [r.getMessage() for r in caplog.records if r.name == cleanup.log.name]
    assert _stored(ch_client, label) == []
    counts = _listed(base, worker, org)["copy_counts"]
    assert counts == {"expired_sources_week": 1, "silent_sources": 1, "withheld_sources": 1}
    # The next pass writes its row, with what that pass counted and nothing carried over.
    again = await _recorded_pass(entry, label)
    assert again == {"expired_silent": 0, "expired_waiting": 0, "silent_over_day": 1}
    (row,) = _stored(ch_client, label)
    assert json.loads(row["detail"]) == {"code": "ok", **again}
