"""A source assigned to a worker subject with mirrored access, against a real ClickHouse
and a running server: each upload's access list is stored beside the copy in the
namespace's mirror, an upload without one is stored nowhere, a list where none belongs is
refused, and the source's removal or the namespace's erasure retires the mirror's copies.

Who a stored list admits is a read-time check of a deployment that requires sign-in. The
cases that read as signed-in people (`tests/integration/fixtures/access.py`) skip on a
server without sign-in and run in CI's auth-on step; the lookups a running server cannot
be made to fail are `tests/unit/test_assigned_mirror_read_plan.py`. Without sign-in a
namespace read, which never reads a mirror there, proves no copy reached the namespace
itself."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import auth_on_sync, unique_org
from tests.integration.fixtures.access import READER as LISTED
from tests.integration.fixtures.access import (
    Principal,
    Probe,
    access,
    assert_invisible,
    leak_probe,
)
from tests.integration.test_assigned_source_ch import _aged, _scan_from
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    POLL,
    WORKER,
    _assigned,
    _claimed,
    _post,
    _upload,
)

PUT = "knowledge.source.worker.put"
READER = "ana@example.com"
OTHER = "ben@example.com"


def _mirrored(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str, dict[str, Any]]:
    """A fresh org with the source `notes` assigned as mirrored, its worker's token and
    the fields every call of the turn it claimed carries."""
    org, worker = _assigned(
        base, mint_test_token, ch_client, worker_source_org, label, access="mirrored"
    )
    turn = _claimed(base, worker, org)
    return org, worker, {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}


def _access(*emails: str, checked_at: datetime | None = None) -> dict[str, Any]:
    at = checked_at or datetime.now(UTC)
    return {"emails": list(emails), "checked_at": at.isoformat()}


def _put(base: str, worker: str, turn: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    answer = _post(base, worker, PUT, {**turn, **body})
    assert answer.status_code == 200, answer.text[:300]
    return dict(answer.json())


def _rows(ch_client: Any, org: str, *, uri: str = "", tag: str = "") -> list[dict[str, Any]]:
    """The live document rows of `org` at `uri`, or carrying `tag`, in any namespace."""
    where = "source_uri = {uri:String}" if uri else "has(tags, {tag:String})"
    rows = ch_client.query(
        "SELECT * FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {where} AND superseded_at IS NULL",
        parameters={"org": org, "uri": uri, "tag": tag},
    ).named_results()
    return [dict(row) for row in rows]


def _live_chunk_versions(ch_client: Any, org: str, namespace: str, uri: str) -> list[int]:
    from server.knowledge.domain.live_chunks import live_chunk_sql

    rows = ch_client.query(
        "SELECT DISTINCT doc_version FROM loom.chunks WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String} "
        f"AND {live_chunk_sql(namespace='ns')} ORDER BY doc_version",
        parameters={"org": org, "ns": namespace, "uri": uri},
    ).result_rows
    return [int(row[0]) for row in rows]


def test_a_mirrored_assignment_claims_with_the_access_capability(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the claim of a mirrored source does not name `access_lists`, or its
    turn does not carry the access, the default bound and a full listing."""
    org, worker = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        "mirror-claim",
        access="mirrored",
    )
    turn = _claimed(control_plane_url, worker, org)
    assert "access_lists" in turn["server_features"]
    source = turn["source"]
    assert (source["access"], source["permission_lag_bound_s"], source["full"]) == (
        "mirrored",
        3600,
        True,
    )


def test_an_upload_with_a_list_lands_in_the_mirror_imported_and_named(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mirrored source's upload lands anywhere but one live row in the
    namespace's mirror, at an address that names its source, with the list and the time
    it was read, the sync's actor and class and no session, or when a namespace read
    finds it."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-lands"
    )
    text = "The quillmarrow pier opens at dawn for the herring boats."
    put = _put(
        control_plane_url, worker, turn, {**_upload("page-1", text), "access": _access(READER)}
    )
    assert put["status"] == "stored", put
    uri = put["source_uri"]
    (row,) = _rows(ch_client, org, uri=uri)
    source_id = uri.rsplit("#", 1)[1]
    assert row["namespace"].startswith("acl-") and uri.startswith(f"source-doc:{source_id}:")
    stored = json.loads(row["access_json"])
    assert stored["emails"] == [READER] and stored["checked_at"]
    assert (row["source_class"], row["actor"], row["user_id"], row["session_id"]) == (
        "imported",
        SYNC_WORKER_ACTOR,
        "-",
        "-",
    )
    assert json.loads(row["metadata"])["source_worker_subject"] == WORKER
    assert f"source-id:{source_id}" in row["tags"]
    assert [r["namespace"] for r in _rows(ch_client, org, tag=f"source-id:{source_id}")] == [
        row["namespace"]
    ]

    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    found = _post(
        control_plane_url,
        viewer,
        "knowledge.search",
        {"org": org, "namespace": HOME, "query": "quillmarrow pier herring", "top_k": 10},
    )
    assert found.status_code == 200, found.text[:300]
    assert "quillmarrow" not in found.text

    # The worker's page of what Loom holds reads the mirror and names the list's time.
    listed = _post(control_plane_url, worker, "knowledge.source.worker.stored", turn)
    assert listed.status_code == 200, listed.text[:300]
    (item,) = listed.json()["items"]
    assert item["document_id"] == "page-1" and item["access_checked_at"]


def test_an_upload_without_a_list_is_not_stored(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mirrored source's upload without a list, with more entries than the
    deployment stores or read ahead of the server's clock is stored anywhere, or when a
    list read a little ahead is stored at a time past the server's."""
    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-absent"
    )
    text = "The marlinspike ledger counts every rope in the loft."
    body = _upload("page-1", text)

    def refused(access: dict[str, Any] | None) -> tuple[str, str, str]:
        put = _put(control_plane_url, worker, turn, {**body, "access": access})
        return put["status"], put["reason"], put["source_uri"]

    assert refused(None) == ("access_missing", "absent", "")
    crowded = _access(*(f"p{n}@example.com" for n in range(10_001)))
    assert refused(crowded) == ("access_missing", "too_many_entries", "")
    ahead = _access(READER, checked_at=datetime.now(UTC) + timedelta(minutes=10))
    assert refused(ahead) == ("access_missing", "checked_at", "")
    assert _rows(ch_client, org, tag="source:notes") == []

    commit = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {**turn, "seq": 1, "counts": {"listed": 1, "access_missing": 3}},
    )
    assert commit.status_code == 200 and commit.json()["status"] == "ok", commit.text[:300]

    # A list read up to five minutes ahead is stored as read at the server's time.
    before = datetime.now(UTC)
    near = _access(READER, checked_at=before + timedelta(minutes=2))
    put = _put(control_plane_url, worker, turn, {**body, "access": near})
    assert put["status"] == "stored", put
    (row,) = _rows(ch_client, org, uri=put["source_uri"])
    checked = datetime.fromisoformat(json.loads(row["access_json"])["checked_at"])
    assert before - timedelta(seconds=5) <= checked <= datetime.now(UTC)


def test_a_namespace_source_refuses_a_list(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an upload to a source every reader of its namespace reads is stored
    with, or without, the list it carries."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-namespace"
    )
    turn = {"org": org, "namespace": HOME, "name": "notes"}
    turn["claim"] = _claimed(control_plane_url, worker, org)["claim"]
    body = {**turn, **_upload("page-1", "A page for every reader."), "access": _access(READER)}
    refused = _post(control_plane_url, worker, PUT, body)
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["field"], detail["reason"]) == ("access", "namespace_source")
    assert _rows(ch_client, org, tag="source:notes") == []


def test_a_bulk_entry_with_a_list_is_refused_with_the_whole_call(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a bulk write stores any entry of a call one of whose entries carries
    an access list."""
    org = unique_org("mirror-bulk")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    entries = [
        {"source_uri": "doc:plain", "content": "A plain note on the tide tables."},
        {"source_uri": "doc:listed", "content": "A listed note.", "access": _access(READER)},
    ]
    refused = _post(
        control_plane_url,
        writer,
        "knowledge.bulk_add",
        {"org": org, "namespace": HOME, "entries": entries},
    )
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["code"], detail["field"], detail["reason"]) == (
        "VALIDATION_FAILED",
        "source",
        "access_needs_source",
    )
    assert _rows(ch_client, org, uri="doc:plain") == []


def test_a_changed_list_on_the_same_text_rewrites_the_row_alone(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the same upload with the same list writes again, or when one with
    another list writes a chunk, keeps the old list or answers other than `unchanged`."""
    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-relist"
    )
    body = _upload("page-1", "The saltgrove ferry leaves on the hour.")
    first = _put(control_plane_url, worker, turn, {**body, "access": _access(READER)})
    assert first["status"] == "stored", first
    uri = first["source_uri"]
    (before,) = _rows(ch_client, org, uri=uri)
    mirror = before["namespace"]
    versions = _live_chunk_versions(ch_client, org, mirror, uri)
    assert versions == [before["version"]]

    again = _put(control_plane_url, worker, turn, {**body, "access": _access(READER)})
    assert (again["status"], again["source_uri"]) == ("unchanged", uri)
    assert _rows(ch_client, org, uri=uri)[0]["version"] == before["version"]

    widened = _put(control_plane_url, worker, turn, {**body, "access": _access(READER, OTHER)})
    assert (widened["status"], widened["source_uri"]) == ("unchanged", uri)
    (after,) = _rows(ch_client, org, uri=uri)
    assert after["version"] > before["version"]
    assert json.loads(after["access_json"])["emails"] == [READER, OTHER]
    assert _live_chunk_versions(ch_client, org, mirror, uri) == versions


def test_stored_pages_mirror_copies_by_the_same_cursor(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the page of a mirrored source's copies cuts at another cursor than a
    namespace source's, names the mirror's suffix, or leaves out a list's time."""
    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-pages"
    )
    for n in range(3):
        text = f"Lighthouse log {n}: the lamp was trimmed at dusk."
        put = _put(
            control_plane_url,
            worker,
            turn,
            {**_upload(f"page-{n}", text), "access": _access(READER)},
        )
        assert put["status"] == "stored", put
    stored = "knowledge.source.worker.stored"
    first = _post(control_plane_url, worker, stored, {**turn, "limit": 2})
    assert first.status_code == 200, first.text[:300]
    page = first.json()
    assert len(page["items"]) == 2 and len(page["next"]) == 64
    int(page["next"], 16)
    second = _post(control_plane_url, worker, stored, {**turn, "limit": 2, "after": page["next"]})
    assert second.status_code == 200, second.text[:300]
    items = page["items"] + second.json()["items"]
    assert sorted(item["document_id"] for item in items) == ["page-0", "page-1", "page-2"]
    assert all(item["access_checked_at"] for item in items)
    assert second.json()["next"] == ""


def test_a_turn_of_another_org_answers_as_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when another org's worker reaches a mirrored source's turn."""
    org, _worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-org"
    )
    other_org = unique_org("mirror-org-other")
    stranger = mint_test_token(org=other_org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    body = {**turn, "org": other_org, **_upload("page-1", "x"), "access": _access(READER)}
    for op, sent in ((PUT, body), ("knowledge.source.worker.stored", {**turn, "org": other_org})):
        answer = _post(control_plane_url, stranger, op, sent)
        assert answer.status_code == 409, answer.text[:300]
        assert answer.json()["detail"]["code"] == "CLAIM_LOST"
        assert org not in answer.text
    assert (
        _post(
            control_plane_url, stranger, "knowledge.source.worker.claim", {"org": other_org, **POLL}
        ).json()["status"]
        == "none"
    )


@pytest.mark.asyncio
async def test_removal_retires_the_mirror_copies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mirrored source's removal answers other than a queued retirement, or
    when the retirement pass leaves a live copy of it in the mirror."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.store import source_retirements as queue

    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-removal"
    )
    put = _put(
        control_plane_url,
        worker,
        turn,
        {**_upload("page-1", "The causeway floods at spring tides."), "access": _access(READER)},
    )
    assert put["status"] == "stored", put
    (row,) = _rows(ch_client, org, uri=put["source_uri"])
    mirror, source_id = row["namespace"], put["source_uri"].rsplit("#", 1)[1]
    tag = f"source-id:{source_id}"
    # The turn ends first: a pass skips a source whose turn holds its lease.
    ended = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {**turn, "seq": 1, "done": True, "listing": "complete", "counts": {"listed": 1}},
    )
    assert ended.status_code == 200, ended.text[:300]

    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="host-control")
    remove = {"org": org, "namespace": HOME, "name": "notes", "confirm": "notes"}
    removed = _post(control_plane_url, host, "knowledge.source.remove", remove)
    assert removed.status_code == 200, removed.text[:300]
    assert (removed.json()["copies"], removed.json()["documents_pending"]) == ("retiring", 0)

    ch = get_client()
    try:
        await ch.connect()
        entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", mirror)
        assert await queue.pending(entry)
        await queue.write(_aged(entry), pending=True)
        with _scan_from(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        assert _rows(ch_client, org, tag=tag) == []
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


def test_the_copy_address_is_the_namespace_address_and_the_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mirrored copy's address is not the namespace form of the document's
    address followed by the source's mark."""
    from server.knowledge.domain.assigned_source import assigned_uri

    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-address"
    )
    put = _put(
        control_plane_url,
        worker,
        turn,
        {**_upload("page/7 ü", "The fogbell rings twice."), "access": _access(READER)},
    )
    source_id = put["source_uri"].rsplit("#", 1)[1]
    digest = hashlib.sha256("page/7 ü".encode()).hexdigest()
    assert put["source_uri"] == f"{assigned_uri(source_id, 'page/7 ü')}#{source_id}"
    assert put["source_uri"].endswith(f"{digest}#{source_id}")


def _signed_in(base: str) -> None:
    """Skips a case of who reads a copy where the server requires no sign-in, since its
    namespace reads never read a mirror there."""
    if not auth_on_sync(base):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")


def _search(probe: Probe, principal: Principal) -> dict[str, Any]:
    found = probe.read(
        principal,
        "knowledge.search",
        {"query": f"{probe.word} beacon reef", "coverage": "full"},
    )
    assert found.status_code == 200, found.text[:300]
    return dict(found.json())


def _finds(probe: Probe, principal: Principal) -> bool:
    return probe.word in json.dumps(_search(probe, principal)["results"])


def test_the_probe_is_invisible_to_every_other_principal(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when anyone but the one reader a copy's list names finds it, its address or
    its title through any read, or reads a count the copy changed, or when that reader
    cannot find it and read it whole."""
    _signed_in(control_plane_url)
    probe = leak_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)
    assert _finds(probe, LISTED)
    got = probe.read(LISTED, "knowledge.get", {"source_uri": probe.address}).json()
    assert got["found"] and probe.word in got["content"], got
    assert_invisible(
        probe,
        [
            Principal("ben", ("writer",)),
            Principal("cy"),
            Principal("dee", ("admin",)),
            Principal("eve", ("admin",), foreign=True),
        ],
    )


def test_a_list_older_than_the_bound_is_withheld_and_counted(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy whose list was read longer ago than the source's bound is served
    to the reader it names, is not counted `acl_stale` once for that reader alone, or
    when the same list read again serves it without writing a chunk."""
    _signed_in(control_plane_url)
    old = datetime.now(UTC) - timedelta(hours=2)
    probe = leak_probe(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        listed=access(LISTED.email, checked_at=old),
    )
    held = _search(probe, LISTED)
    assert probe.word not in json.dumps(held["results"])
    assert held["coverage"]["withheld"] == {"acl_stale": 1}, held["coverage"]
    assert "acl_stale" not in _search(probe, Principal("ben"))["coverage"]["withheld"]

    (row,) = _rows(ch_client, probe.org, uri=probe.copy_uri)
    versions = _live_chunk_versions(ch_client, probe.org, row["namespace"], probe.copy_uri)
    document_id = probe.title.removeprefix("Page ")
    text = f"The {probe.word} beacon marks the reef at the harbour mouth."
    again = probe.worker.put(document_id, text, access=access(LISTED.email))
    assert (again["status"], again["source_uri"]) == ("unchanged", probe.copy_uri)
    assert _finds(probe, LISTED)
    assert _live_chunk_versions(ch_client, probe.org, row["namespace"], probe.copy_uri) == (
        versions
    )


def test_a_groups_only_list_admits_nobody(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy whose list names only an upstream group is found by anyone, the
    namespace's administrator included, or is counted in a reader's coverage."""
    _signed_in(control_plane_url)
    probe = leak_probe(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        listed=access(groups=["team-x"]),
    )
    for principal in (LISTED, Principal("ben"), Principal("dee", ("admin",))):
        searched = _search(probe, principal)
        assert probe.word not in json.dumps(searched["results"]), principal
        assert searched["coverage"]["withheld"] == {}, (principal, searched["coverage"])


def test_a_widened_list_admits_the_reader_it_adds(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a reader a copy's list leaves out finds it, or does not find it once
    the same text is uploaded again with a list that names them."""
    _signed_in(control_plane_url)
    probe = leak_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)
    ben = Principal("ben")
    assert not _finds(probe, ben)
    document_id = probe.title.removeprefix("Page ")
    text = f"The {probe.word} beacon marks the reef at the harbour mouth."
    widened = probe.worker.put(document_id, text, access=access(LISTED.email, ben.email))
    assert widened["status"] == "unchanged", widened
    assert _finds(probe, ben) and _finds(probe, LISTED)


@pytest.mark.asyncio
async def test_erasing_the_namespace_leaves_no_copy_in_its_mirror(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an erasure of the namespace leaves a live document or chunk of a
    mirrored source's copy in the namespace's mirror."""
    org, worker, turn = _mirrored(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "mirror-erased"
    )
    put = _put(
        control_plane_url,
        worker,
        turn,
        {**_upload("page-1", "The breakwater lamp burns whale oil."), "access": _access(READER)},
    )
    assert put["status"] == "stored", put
    (row,) = _rows(ch_client, org, uri=put["source_uri"])
    mirror = row["namespace"]
    assert _live_chunk_versions(ch_client, org, mirror, put["source_uri"])
    # The turn ends first: the saga waits out a source whose turn is running.
    ended = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {**turn, "seq": 1, "done": True, "listing": "complete", "counts": {"listed": 1}},
    )
    assert ended.status_code == 200, ended.text[:300]
    admin = mint_test_token(org=org, namespaces=["*"], roles=["admin"], subject="olga")
    asked = {
        "org": org,
        "scope_type": "namespace",
        "scope_value": HOME,
        "requester": "ops@example.com",
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180) as client:
        erased = await client.post(
            "/v1/erasure.request", json=asked, headers={"Authorization": f"Bearer {admin}"}
        )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text[:400]
    assert erased.json()["residue_count"] == 0, erased.json()["residue"]
    assert _rows(ch_client, org, uri=put["source_uri"]) == []
    assert _live_chunk_versions(ch_client, org, mirror, put["source_uri"]) == []
