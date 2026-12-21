"""Switching a source assigned to a worker subject between `namespace` and `mirrored`
access, against a real ClickHouse and a running server: a narrowing withholds the
namespace's copies once the call returns and starts the next turn, a full one of the
mirrored source, only once their retirement cleared, and no retired copy is restored to
the namespace's readers, nor are they served once the source is removed before they
retire; a widening is written only with the
`preview_sha256` of a preview that showed the namespace's grants as they are; a second
switch waits for the first one's copies; and a namespace administrator is shown the
source's access counts, which no viewer is."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration import _in_process
from tests.integration._eventually import within_cache_life
from tests.integration._resources import grant_rows
from tests.integration.test_assigned_mirror_source import READER, _access, _mirrored, _put, _rows
from tests.integration.test_assigned_source_ch import _aged, _scan_from
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    POLL,
    WORKER,
    _assigned,
    _claimed,
    _post,
    _upload,
)

ASSIGN = "knowledge.source.worker_assign"
COMMIT = "knowledge.source.worker.commit"
COUNTS = ("access_missing", "access_stale", "withheld_n1")


def _body(org: str, **fields: Any) -> dict[str, Any]:
    """The assignment `_assigned` made, with `fields` in place of what it sent."""
    return {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "worker_subject": WORKER,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-1"}, {"id": "page-2"}],
        **fields,
    }


def _host(mint_test_token: Any, org: str, subject: str = HOST) -> str:
    return str(mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=subject))


def _refused(answer: httpx.Response, code: str, reason: str = "") -> None:
    assert answer.status_code in (403, 409), answer.text[:300]
    detail = answer.json()["detail"]
    assert detail["code"] == code, detail
    if reason:
        assert detail["reason"] == reason, detail


def _listed(base: str, token: str, org: str) -> set[str]:
    """The addresses `knowledge.list` answers of the org's home."""
    listed = _post(base, token, "knowledge.list", {"org": org, "namespace": HOME, "limit": 100})
    assert listed.status_code == 200, listed.text[:300]
    return {row["source_uri"] for row in listed.json()["rows"]}


def _no_turn(base: str, worker: str, org: str) -> None:
    waiting = _post(base, worker, "knowledge.source.worker.claim", {"org": org, **POLL})
    assert waiting.status_code == 200, waiting.text[:300]
    assert waiting.json()["status"] == "none", waiting.text[:300]


def _ended(base: str, worker: str, turn: dict[str, Any], **counts: int) -> None:
    done = {"seq": 1, "done": True, "listing": "complete", "counts": counts}
    ended = _post(base, worker, COMMIT, {**turn, **done})
    assert ended.status_code == 200, ended.text[:300]


def _switches(ch_client: Any, org: str) -> list[dict[str, Any]]:
    """The subjects of the org's audit rows of an assignment that switched its source,
    oldest first."""
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    rows = ch_client.query(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String} "
        "AND event_type = {op:String} ORDER BY ts",
        parameters={"org": org, "op": ASSIGN},
    ).result_rows
    subjects = [json.loads(row[0]) for row in rows]
    return [subject for subject in subjects if subject.get("switch")]


@pytest.mark.asyncio
async def test_a_narrowing_withholds_the_namespace_copies_then_sends_every_document_mirrored(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when another administrator switches the source, when a switch to `mirrored`
    leaves a namespace copy listed once it returned or deletes one before a retirement
    pass, when a turn starts while the entry waits, when a retired namespace copy is
    restored once the entry cleared, or when the turn after it is not a full one of the
    mirrored source."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.store import source_retirements as queue

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "switch-narrow"
    )
    claimed = _claimed(control_plane_url, worker, org)
    source_id = claimed["source"]["source_id"]
    turn = {"org": org, "namespace": HOME, "name": "notes", "claim": claimed["claim"]}
    text = "The slate crates leave the quay on the noon tide."
    put = _put(control_plane_url, worker, turn, _upload("page-1", text))
    assert put["status"] == "stored", put
    uri = put["source_uri"]
    _ended(control_plane_url, worker, turn, listed=2, uploaded=1)
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    assert uri in _listed(control_plane_url, viewer, org)

    other = _host(mint_test_token, org, subject="other")
    refused = _post(control_plane_url, other, ASSIGN, _body(org, access="mirrored"))
    _refused(refused, "SOURCE_MANAGED_BY_REGISTRANT")

    switched = _post(
        control_plane_url, _host(mint_test_token, org), ASSIGN, _body(org, access="mirrored")
    )
    assert switched.status_code == 200, switched.text[:300]
    assert switched.json() == {
        "name": "notes",
        "source_id": source_id,
        "created": False,
        "changed": True,
        "switch": "narrow",
    }
    # Withheld from the namespace's readers, and still stored until the entry clears.
    assert await within_cache_life(lambda: uri not in _listed(control_plane_url, viewer, org))
    assert [row["namespace"] for row in _rows(ch_client, org, uri=uri)] == [HOME]
    _no_turn(control_plane_url, worker, org)
    (audited,) = _switches(ch_client, org)
    assert (audited["access"], audited["switch"], audited["preview_sha256_sent"]) == (
        "mirrored",
        "narrow",
        False,
    )

    ch = get_client()
    try:
        await ch.connect()
        entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME, queue.ACCESS_CHANGED)
        with _scan_from(entry):
            await cleanup.run_once()
        # The pass retires the copies and keeps the entry until it is aged: an upload
        # sent before the switch may still land.
        assert await queue.pending(entry)
        assert _rows(ch_client, org, uri=uri) == []
        _no_turn(control_plane_url, worker, org)
        await queue.write(_aged(entry), pending=True)
        with _scan_from(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()

    # Restored, the copy would be read by every reader of the namespace again.
    restored = _post(
        control_plane_url,
        _host(mint_test_token, org),
        "knowledge.restore",
        {"org": org, "namespace": HOME, "source_uri": uri},
    )
    assert restored.status_code == 200, restored.text[:300]
    assert (restored.json()["restored"], restored.json()["reason"]) == (False, "not_restorable")
    assert uri not in _listed(control_plane_url, viewer, org)

    again = _claimed(control_plane_url, worker, org)
    assert (again["source"]["access"], again["source"]["full"]) == ("mirrored", True)
    assert "access_lists" in again["server_features"]
    turn = {**turn, "claim": again["claim"]}
    mirrored = _put(
        control_plane_url, worker, turn, {**_upload("page-1", text), "access": _access(READER)}
    )
    assert mirrored["status"] == "stored", mirrored
    (row,) = _rows(ch_client, org, uri=mirrored["source_uri"])
    assert row["namespace"].startswith("acl-") and mirrored["source_uri"].endswith(source_id)
    assert uri not in _listed(control_plane_url, viewer, org)


@pytest.mark.asyncio
async def test_a_narrowed_source_removed_before_its_copies_retire_keeps_them_withheld(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the namespace copies a narrowing left are served again once the source
    is removed before their retirement, read by a process with no stamp kept, or when one
    of them is restored once the retirement cleared and only the removed row names the
    source."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.app import copy_freshness
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.store import source_retirements as queue

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "switch-removed"
    )
    claimed = _claimed(control_plane_url, worker, org)
    source_id = claimed["source"]["source_id"]
    turn = {"org": org, "namespace": HOME, "name": "notes", "claim": claimed["claim"]}
    put = _put(control_plane_url, worker, turn, _upload("page-1", "The ferry log names a tide."))
    assert put["status"] == "stored", put
    uri = put["source_uri"]
    _ended(control_plane_url, worker, turn, listed=2, uploaded=1)
    host = _host(mint_test_token, org)
    switched = _post(control_plane_url, host, ASSIGN, _body(org, access="mirrored"))
    assert switched.status_code == 200, switched.text[:300]
    remove = {"org": org, "namespace": HOME, "name": "notes", "confirm": "notes"}
    removed = _post(control_plane_url, host, "knowledge.source.remove", remove)
    assert removed.status_code == 200, removed.text[:300]
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    assert uri not in _listed(control_plane_url, viewer, org)

    ch = get_client()
    try:
        await ch.connect()
        # A process that kept no stamp reads the switch's entry, not the removed row.
        copy_freshness.reset()
        assert (await copy_freshness.withheld(org, [HOME])).hides(HOME, uri)
        entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME, queue.ACCESS_CHANGED)
        await queue.write(_aged(entry), pending=True)
        with _scan_from(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        assert _rows(ch_client, org, uri=uri) == []
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()

    restored = _post(
        control_plane_url,
        host,
        "knowledge.restore",
        {"org": org, "namespace": HOME, "source_uri": uri},
    )
    assert restored.status_code == 200, restored.text[:300]
    assert (restored.json()["restored"], restored.json()["reason"]) == (False, "not_restorable")
    assert uri not in _listed(control_plane_url, viewer, org)


def test_a_removal_for_good_of_a_narrowed_source_purges_its_namespace_copies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a removal with the documents of a source switched to `mirrored` before
    its namespace copies retired leaves one of them live, or restorable until the restore
    window ends, instead of purging it as it purges the mirror's."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "switch-for-good"
    )
    claimed = _claimed(control_plane_url, worker, org)
    turn = {"org": org, "namespace": HOME, "name": "notes", "claim": claimed["claim"]}
    put = _put(control_plane_url, worker, turn, _upload("page-1", "The pier lamps burn amber."))
    assert put["status"] == "stored", put
    uri = put["source_uri"]
    _ended(control_plane_url, worker, turn, listed=2, uploaded=1)
    host = _host(mint_test_token, org)
    switched = _post(control_plane_url, host, ASSIGN, _body(org, access="mirrored"))
    assert switched.status_code == 200, switched.text[:300]
    remove = {"org": org, "namespace": HOME, "name": "notes", "confirm": "notes"}
    removed = _post(
        control_plane_url, host, "knowledge.source.remove", {**remove, "delete_documents": True}
    )
    assert removed.status_code == 200, removed.text[:300]
    assert _rows(ch_client, org, uri=uri) == []
    at = {"org": org, "namespace": HOME, "source_uri": uri}
    back = _post(control_plane_url, host, "knowledge.restore", at).json()
    assert (back["restored"], back["reason"], back["purge_cause"]) == (
        False,
        "purged",
        "source_removed",
    )


def test_a_widening_is_written_only_with_the_hash_of_a_current_preview(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a switch to `namespace` is written without a `preview_sha256`, or with
    the one a preview answered before a grant was added to the namespace, when the
    preview does not count that grant, or when a turn or another switch is taken while
    the mirror's copies wait for their retirement."""
    from server.core.ch import get_client

    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "switch-widen"
    )
    put = _put(
        control_plane_url,
        worker,
        turn,
        {**_upload("page-1", "The ferry bell rings twice."), "access": _access(READER)},
    )
    assert put["status"] == "stored", put
    _ended(control_plane_url, worker, turn, listed=2, uploaded=1)
    host = _host(mint_test_token, org)
    widen = _body(org, access="namespace")

    def preview() -> dict[str, Any]:
        shown = _post(control_plane_url, host, "knowledge.source.worker_assign_preview", widen)
        assert shown.status_code == 200, shown.text[:300]
        answer = dict(shown.json())
        assert (answer["switch"], answer["copies"], answer["access_stale"]) == ("widen", 1, 0)
        return answer

    _refused(
        _post(control_plane_url, host, ASSIGN, widen), "PRECONDITION_FAILED", "preview_required"
    )
    first = preview()
    assert len(first["preview_sha256"]) == 64 and first["readers"] >= 1
    assert preview()["preview_sha256"] == first["preview_sha256"]

    grant = {
        "org": org,
        "namespace": HOME,
        "subject": "gil",
        "role": "viewer",
        "granted_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
        "granted_by": HOST,
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }
    _in_process.run(lambda: grant_rows(get_client(), [grant]))
    stale = {**widen, "preview_sha256": first["preview_sha256"]}
    _refused(
        _post(control_plane_url, host, ASSIGN, stale), "PRECONDITION_FAILED", "preview_changed"
    )
    second = preview()
    assert second["readers"] == first["readers"] + 1
    assert second["preview_sha256"] != first["preview_sha256"]

    confirmed = _post(
        control_plane_url, host, ASSIGN, {**widen, "preview_sha256": second["preview_sha256"]}
    )
    assert confirmed.status_code == 200, confirmed.text[:300]
    assert (confirmed.json()["switch"], confirmed.json()["changed"]) == ("widen", True)
    _no_turn(control_plane_url, worker, org)
    again = _post(control_plane_url, host, ASSIGN, _body(org, access="mirrored"))
    _refused(again, "SOURCE_RETIRING")
    # The audit names the switch and that a hash was sent, never the hash.
    (audited,) = _switches(ch_client, org)
    assert (audited["switch"], audited["preview_sha256_sent"]) == ("widen", True)
    assert second["preview_sha256"] not in json.dumps(audited)


def test_an_administrator_is_shown_the_access_counts_and_a_viewer_is_not(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a namespace administrator's list or inspect of a mirrored source does
    not count the copies whose list is past the source's bound and the last turn's
    documents without a list or kept back, or when a viewer is answered any of them."""
    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "switch-counts"
    )
    old = datetime.now(UTC) - timedelta(hours=2)
    for page, listed in (("page-1", _access(READER)), ("page-2", _access(READER, checked_at=old))):
        put = _put(
            control_plane_url,
            worker,
            turn,
            {**_upload(page, f"The {page} of the tide table."), "access": listed},
        )
        assert put["status"] == "stored", put
    _ended(control_plane_url, worker, turn, listed=4, uploaded=2, access_missing=1, withheld_n1=1)

    at = {"org": org, "namespace": HOME}
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    for token, shown in ((_host(mint_test_token, org), (1, 1, 1)), (viewer, None)):
        listed = _post(control_plane_url, token, "knowledge.source.list", at)
        assert listed.status_code == 200, listed.text[:300]
        (entry,) = listed.json()["sources"]
        inspected = _post(
            control_plane_url, token, "knowledge.source.inspect", {**at, "name": "notes"}
        )
        assert inspected.status_code == 200, inspected.text[:300]
        for answer in (entry, inspected.json()):
            if shown is None:
                assert not set(COUNTS) & set(answer), answer
            else:
                assert tuple(answer[field] for field in COUNTS) == shown, answer
