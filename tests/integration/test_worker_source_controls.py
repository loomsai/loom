"""Pause, resume and refresh of a worker source, against a real ClickHouse and a running
server: who may pause each kind, what each answer says of the stored copies, the refusal
a paused source gives a refresh, and what list and inspect show to which caller. Then a
registration's replaced selection: what the preview and the registration answer and
refuse, which copies the turn that follows keeps, reads and retires, and two races.

A source worker's registration is written with the registry's own writer
(`insert_worker_registration`); a source assigned to a worker subject through its op."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
import uuid
import weakref
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration._source_states import stored_detail
from tests.integration._sources import NAME as NATIVE
from tests.integration._sources import seed_source

TEAM = "team"
OWNER = "olga"
WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32
RESOURCES = ("doc:one", "doc:two", "doc:three")


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


def _code(answer: httpx.Response) -> tuple[int, str]:
    detail = answer.json().get("detail")
    return answer.status_code, str(detail.get("code")) if isinstance(detail, dict) else ""


def _registration(org: str, name: str = "handbook", **fields: Any) -> Any:
    """A source worker's registration row of `org`'s namespace `team`, owned by `olga`."""
    from server.knowledge.domain.mcp_identity import ResourceIdentity
    from server.knowledge.domain.mcp_worker_source import (
        WorkerSourceConfig,
        encode_worker_source,
    )

    values: dict[str, Any] = {
        "version": 1,
        "worker_id": UUID(int=3),
        "profile_digest": "b" * 64,
        "approval_generation": 7,
        "owner_connection_id": UUID(int=4),
        "owner_connection_generation": 9,
        "selection_generation": 1,
        "mode": "snapshot",
        "reader_policy": "owner_only",
    }
    return encode_worker_source(
        org=org,
        namespace=TEAM,
        name=name,
        source_id=uuid.uuid4(),
        owner=OWNER,
        config=WorkerSourceConfig(**(values | fields)),
        selection=tuple(ResourceIdentity(type="resource", id=i) for i in RESOURCES),
    )


def _store(row: Any) -> None:
    """Write `row` through the one writer of an active worker registration."""

    async def write() -> None:
        from server.core.ch import get_client
        from server.knowledge.store import sources

        ch = get_client()
        await ch.connect()
        try:
            await sources.insert_worker_registration(row)
        finally:
            await ch.disconnect()

    asyncio.run(write())


def _version(ch_client: Any, org: str, namespace: str, name: str) -> int:
    """The version of the source's registry row, which every write of it raises. A count
    of the stored rows would not do: a merge folds older versions away."""
    rows = ch_client.query(
        "SELECT version FROM loom.knowledge_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}",
        parameters={"org": org, "ns": namespace, "name": name},
    ).result_rows
    return int(rows[0][0])


def _requested(ch_client: Any, org: str, namespace: str, name: str) -> str:
    """The stamp of the sync request that waits in the source's state, '' when none does."""
    return str(stored_detail(ch_client, org, namespace, name).get("requested_at") or "")


def _assigned(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str, str]:
    """A fresh org whose agent `scout` has its home and the source `notes` assigned to
    it: the org, the token of the subject that assigned it and the worker subject's."""
    return _assigned_in(base, mint_test_token, ch_client, worker_source_org(unique_org(label)))


def _assigned_in(base: str, mint_test_token: Any, ch_client: Any, org: str) -> tuple[str, str, str]:
    """`_assigned`, in the org given."""
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    made = _post(
        base,
        host,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": HOME,
            "name": "notes",
            "worker_subject": WORKER,
            "reader": "pages",
            "ref": "notes-1",
            "generation": 3,
            "profile_digest": DIGEST,
            "selection": "selected",
            "items": [{"id": "page-1"}, {"id": "page-2"}],
        },
    )
    assert made.status_code == 200, made.text[:300]
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    return org, host, worker


def _upload_one(base: str, worker: str, org: str) -> None:
    """The worker subject claims its source's turn, uploads one copy and ends the turn."""
    at = {"org": org, "namespace": HOME, "name": "notes"}
    poll = {"org": org, "readers": ["pages"], "profile_digests": [DIGEST]}
    turn = _post(base, worker, "knowledge.source.worker.claim", poll)
    assert turn.status_code == 200 and turn.json()["status"] == "claimed", turn.text[:300]
    text = "# Rota\n\nThe lamp is trimmed at dusk by the second keeper."
    put = _post(
        base,
        worker,
        "knowledge.source.worker.put",
        {
            **at,
            "claim": turn.json()["claim"],
            "document_id": "page-1",
            "revision": "r1",
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "title": "Page page-1",
            "mime_type": "text/markdown",
            "payload": text,
        },
    )
    assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
    done = _post(
        base,
        worker,
        "knowledge.source.worker.commit",
        {**at, "claim": turn.json()["claim"], "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200, done.text[:300]


def _entry(base: str, token: str, org: str, namespace: str, name: str) -> dict[str, Any]:
    listed = _post(base, token, "knowledge.source.list", {"org": org, "namespace": namespace})
    assert listed.status_code == 200, listed.text[:300]
    (entry,) = [s for s in listed.json()["sources"] if s["name"] == name]
    return dict(entry)


def test_a_pause_sent_twice_writes_one_version(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a pause the source already holds writes a second row version, for a
    source worker's registration or an assigned source, or when the second call answers
    something else than the first."""
    base = control_plane_url
    org, host, _worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-twice")
    _store(_registration(org))
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    for token, namespace, name in ((admin, TEAM, "handbook"), (host, HOME, "notes")):
        at = {"org": org, "namespace": namespace, "name": name}
        before = _version(ch_client, org, namespace, name)
        first = _post(base, token, "knowledge.source.update", {**at, "paused": True})
        assert first.status_code == 200, first.text[:300]
        paused = _version(ch_client, org, namespace, name)
        assert paused > before
        again = _post(base, token, "knowledge.source.update", {**at, "paused": True})
        assert again.status_code == 200 and again.json() == first.json(), again.text[:300]
        assert _version(ch_client, org, namespace, name) == paused
        assert _entry(base, token, org, namespace, name)["paused"] is True
        resumed = _post(base, token, "knowledge.source.update", {**at, "paused": False})
        assert resumed.status_code == 200 and resumed.json()["copies"] == "kept"
        assert _version(ch_client, org, namespace, name) > paused
        assert _entry(base, token, org, namespace, name)["paused"] is False
        unchanged = _post(base, token, "knowledge.source.update", {**at, "paused": False})
        assert unchanged.status_code == 200 and unchanged.json() == resumed.json()
    # A registration's pause keeps its copies; a paused assigned source without one holds none.
    assert first.json()["copies"] == "none"


RESUME = "resume it with knowledge.source.update (paused: false), then ask again"


def test_a_refresh_of_a_paused_source_is_refused_by_name_for_both_kinds(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a paused source's refresh answers as a source that does not exist, when
    the refusal does not name the resume, or when it records a request all the same."""
    base = control_plane_url
    org, host, _worker = _assigned(
        base, mint_test_token, ch_client, worker_source_org, "wsc-refuse"
    )
    _store(_registration(org))
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    for pauses, asks, namespace, name in (
        (admin, admin, TEAM, "handbook"),
        (host, writer, HOME, "notes"),
    ):
        at = {"org": org, "namespace": namespace, "name": name}
        paused = _post(base, pauses, "knowledge.source.update", {**at, "paused": True})
        assert paused.status_code == 200, paused.text[:300]
        refused = _post(base, asks, "knowledge.source.sync_now", at)
        assert _code(refused) == (409, "SOURCE_PAUSED"), refused.text[:300]
        assert refused.json()["detail"]["message"] == f"source {name!r} is paused; {RESUME}"
        assert _requested(ch_client, org, namespace, name) == ""
        # Resumed, the same call records one request, and a second call leaves it as it is.
        resumed = _post(base, pauses, "knowledge.source.update", {**at, "paused": False})
        assert resumed.status_code == 200, resumed.text[:300]
        asked = _post(base, asks, "knowledge.source.sync_now", {**at, "full": True})
        assert asked.status_code == 200 and asked.json()["copies"] == "kept", asked.text[:300]
        assert asked.json()["starts_after"] == ""
        stamp = _requested(ch_client, org, namespace, name)
        assert stamp
        again = _post(base, asks, "knowledge.source.sync_now", at)
        assert again.status_code == 200 and again.json() == asked.json()
        assert _requested(ch_client, org, namespace, name) == stamp
    # A registration has no listing: `full` is not recorded for it.
    stored = stored_detail(ch_client, org, TEAM, "handbook")
    assert stored and not stored.get("full")


def _sign_in_on(base: str) -> bool:
    """Whether the server under test checks bearers: a read route answers 401 without one."""
    return httpx.get(f"{base}/v1/me/service_accounts", timeout=10).status_code == 401


def test_only_the_owner_or_an_admin_pauses_a_registered_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a writer of the namespace who neither owns the registration nor
    administers the namespace pauses, resumes or refreshes it, or when a refused call
    writes a row version or a request. The refusal is the one the registration's removal
    gives: a person who is not the owner is answered as an owner whose account is
    unavailable, and a caller the server cannot verify as a person (a service account,
    or anyone with sign-in off) as one without a personal identity."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-operator"))
    _store(_registration(org))
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    before = _version(ch_client, org, TEAM, "handbook")
    # A person's sign-in session, which is what the server verifies as a person.
    person = mint_test_token(
        org=org,
        namespaces=[TEAM],
        roles=["writer"],
        subject="wes",
        is_service_account=False,
        session_id=f"session-{uuid.uuid4().hex[:8]}",
        first_party=True,
    )
    service = mint_test_token(org=org, namespaces=[TEAM], roles=["writer"], subject="sa:job")
    # With sign-in off the server verifies no caller as a person, so the person is
    # answered as the service account is.
    not_owner = (422, "CONNECTION_UNAVAILABLE") if _sign_in_on(base) else (403, "AUTH_INSUFFICIENT")
    for op, body in (
        ("knowledge.source.update", {**at, "paused": True}),
        ("knowledge.source.update", {**at, "paused": False}),
        ("knowledge.source.sync_now", at),
    ):
        refused = _post(base, person, op, body)
        assert _code(refused) == not_owner, (op, refused.text[:300])
        refused = _post(base, service, op, body)
        assert _code(refused) == (403, "AUTH_INSUFFICIENT"), (op, refused.text[:300])
    assert _version(ch_client, org, TEAM, "handbook") == before
    assert _requested(ch_client, org, TEAM, "handbook") == ""
    # Positive control: the namespace's administrator pauses it.
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    paused = _post(base, admin, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200 and paused.json()["copies"] == "kept", paused.text[:300]
    assert _version(ch_client, org, TEAM, "handbook") > before


def test_only_the_registrant_pauses_an_assigned_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when anyone but the subject that assigned the source pauses or resumes it:
    another administrator of the namespace, its worker subject or a platform admin."""
    base = control_plane_url
    org, host, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-owner")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    before = _version(ch_client, org, HOME, "notes")
    other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="ada")
    platform = mint_test_token(
        org=org, namespaces=["*"], roles=["admin", "platform_admin"], subject="operator"
    )
    for token in (other, worker, platform):
        for flag in (True, False):
            refused = _post(base, token, "knowledge.source.update", {**at, "paused": flag})
            assert _code(refused) == (403, "SOURCE_MANAGED_BY_REGISTRANT"), refused.text[:300]
    assert _version(ch_client, org, HOME, "notes") == before
    paused = _post(base, host, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200, paused.text[:300]
    assert _version(ch_client, org, HOME, "notes") > before


def test_a_pause_of_an_assigned_source_names_when_its_copies_are_withheld_and_deleted(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a pause of a source that holds a copy does not say `expiring` with the
    two times its list entry shows, when the second pause answers otherwise, or when a
    source without a copy answers times for copies it does not hold."""
    base = control_plane_url
    org, host, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-expire")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    empty = _post(base, host, "knowledge.source.update", {**at, "paused": True})
    assert empty.status_code == 200, empty.text[:300]
    assert (empty.json()["copies"], empty.json()["copies_withheld_at"]) == ("none", "")
    assert empty.json()["copies_delete_at"] == ""
    resumed = _post(base, host, "knowledge.source.update", {**at, "paused": False})
    assert resumed.status_code == 200 and resumed.json()["copies"] == "kept", resumed.text[:300]
    assert resumed.json()["copies_withheld_at"] == resumed.json()["copies_delete_at"] == ""

    _upload_one(base, worker, org)
    paused = _post(base, host, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200 and paused.json()["copies"] == "expiring", paused.text[:300]
    sync = _entry(base, host, org, HOME, "notes")["sync"]
    assert sync["copies_withheld_at"] and sync["copies_delete_at"]
    shown = (paused.json()["copies_withheld_at"], paused.json()["copies_delete_at"])
    assert shown == (sync["copies_withheld_at"], sync["copies_delete_at"])
    again = _post(base, host, "knowledge.source.update", {**at, "paused": True})
    assert again.status_code == 200 and again.json() == paused.json()
    # The paused source is not claimed by its worker subject.
    poll = {"org": org, "readers": ["pages"], "profile_digests": [DIGEST]}
    claim = _post(base, worker, "knowledge.source.worker.claim", poll)
    assert claim.status_code == 200 and claim.json()["status"] == "none", claim.text[:300]


def test_remove_says_what_happens_to_the_copies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a removal's `copies` says `retiring` for a source that stores nothing,
    `none` for one whose copies are being removed, or any word for a native source."""
    base = control_plane_url
    org, host, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-remove")
    admin = mint_test_token(org=org, namespaces=[TEAM, HOME], roles=["admin"], subject="ada")

    def remove(token: str, namespace: str, name: str) -> dict[str, Any]:
        body = {"org": org, "namespace": namespace, "name": name, "confirm": name}
        removed = _post(base, token, "knowledge.source.remove", body)
        assert removed.status_code == 200, removed.text[:300]
        return dict(removed.json())

    # An assigned source that holds a copy, then the same assignment made again without one.
    _upload_one(base, worker, org)
    assert remove(host, HOME, "notes")["copies"] == "retiring"
    # A registration in a namespace without a mirror, and a `live` one, store nothing.
    _store(_registration(org))
    _store(_registration(org, name="lookup", mode="live"))
    assert remove(admin, TEAM, "handbook")["copies"] == "none"
    assert remove(admin, TEAM, "lookup")["copies"] == "none"
    # A native source is not a worker source: no word.
    seed_source(ch_client, org, TEAM)
    assert remove(admin, TEAM, NATIVE)["copies"] == ""
    other = worker_source_org(unique_org("wsc-remove-empty"))
    _org, other_host, _other_worker = _assigned_in(base, mint_test_token, ch_client, other)
    body = {"org": other, "namespace": HOME, "name": "notes", "confirm": "notes"}
    removed = _post(base, other_host, "knowledge.source.remove", body)
    assert removed.status_code == 200 and removed.json()["copies"] == "none", removed.text[:300]


def test_the_list_shows_the_pause_to_every_reader_and_the_state_to_an_admin(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a reader of the namespace is not shown that a worker source is paused,
    when a reader is shown the registration's turn state, or when an administrator of
    the namespace cannot tell a state that was never recorded from one withheld."""
    base = control_plane_url
    org, host, _worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-list")
    _store(_registration(org))
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    reader = mint_test_token(org=org, namespaces=[TEAM, HOME], roles=["viewer"], subject="rita")
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    for token in (reader, admin):
        assert _entry(base, token, org, TEAM, "handbook")["paused"] is False
    asked = _post(base, admin, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    paused = _post(base, admin, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200, paused.text[:300]
    held = _post(
        base,
        host,
        "knowledge.source.update",
        {"org": org, "namespace": HOME, "name": "notes", "paused": True},
    )
    assert held.status_code == 200, held.text[:300]

    seen = _entry(base, reader, org, TEAM, "handbook")
    assert seen["paused"] is True and seen["owned_by_caller"] is False
    worker = seen["worker"]
    assert (worker["status"], worker["last_synced_at"], worker["requested_at"]) == (None,) * 3
    assert worker["worker_id"] is None and worker["resources"] is None
    assert _entry(base, reader, org, HOME, "notes")["paused"] is True
    # The administrator: nothing recorded of a turn yet (''), and the request that waits.
    shown = _entry(base, admin, org, TEAM, "handbook")["worker"]
    assert (shown["status"], shown["last_synced_at"]) == ("", "")
    assert shown["requested_at"] == _requested(ch_client, org, TEAM, "handbook") != ""
    # The selected ids are the owner's alone, and never on the list.
    assert shown["resources"] is None and shown["connection_id"] is None
    # A native source is never paused.
    seed_source(ch_client, org, TEAM)
    assert _entry(base, admin, org, TEAM, NATIVE)["paused"] is False


def test_inspect_answers_no_selected_id_to_an_admin_or_a_reader(
    control_plane_url: str, mint_test_token: Any, worker_source_org: Any
) -> None:
    """Fails when inspect answers a registration's selected resource ids to a caller who
    is not its owner: an administrator of the namespace is shown the worker and its
    turn's state, never the ids."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-inspect"))
    _store(_registration(org))
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    reader = mint_test_token(org=org, namespaces=[TEAM], roles=["viewer"], subject="rita")
    for token in (admin, reader):
        answer = _post(base, token, "knowledge.source.inspect", at)
        assert answer.status_code == 200, answer.text[:300]
        assert not any(resource in answer.text for resource in RESOURCES)
        worker = answer.json()["worker"]
        assert worker["resources"] is None and worker["resource_count"] == len(RESOURCES)
        assert answer.json()["assignment"] is None and answer.json()["paused"] is False
    assert _post(base, admin, "knowledge.source.inspect", at).json()["worker"]["status"] == ""
    assert _post(base, reader, "knowledge.source.inspect", at).json()["worker"]["status"] is None


def test_inspect_answers_the_assignments_fields_to_the_registrant_alone(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the connection, generation or profile of an assignment is answered to
    anyone but the subject that assigned it, or when that subject cannot read back what
    it wrote."""
    base = control_plane_url
    org, host, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-block")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    own = _post(base, host, "knowledge.source.inspect", at)
    assert own.status_code == 200, own.text[:300]
    assert own.json()["assignment"] == {
        "ref": "notes-1",
        "generation": 3,
        "profile_digest": DIGEST,
        "selection": "selected",
        "changed_since": False,
    }
    other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="ada")
    reader = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="rita")
    for token in (other, reader, worker):
        answer = _post(base, token, "knowledge.source.inspect", at)
        assert answer.status_code == 200 and answer.json()["assignment"] is None
        assert DIGEST not in answer.text and "notes-1" not in answer.text
    # The list is read by every member and carries no block.
    assert "assignment" not in _entry(base, host, org, HOME, "notes")


def test_a_caller_of_another_namespace_reads_a_missing_source(
    control_plane_url: str, mint_test_token: Any, worker_source_org: Any
) -> None:
    """Fails when a caller without the operation's role on the source's namespace gets
    another answer than a namespace that does not exist gives: the status or the code
    would tell that the source is there."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-elsewhere"))
    _store(_registration(org))
    outsider = mint_test_token(org=org, namespaces=["elsewhere"], roles=["admin"], subject="eve")
    named = {"org": org, "name": "handbook"}
    for op, body in (
        ("knowledge.source.update", {**named, "paused": True}),
        ("knowledge.source.sync_now", named),
        ("knowledge.source.inspect", named),
    ):
        closed = _post(base, outsider, op, {**body, "namespace": TEAM})
        absent = _post(base, outsider, op, {**body, "namespace": f"missing-{uuid.uuid4().hex[:6]}"})
        assert closed.status_code == absent.status_code != 200, (op, closed.text, absent.text)
        assert _code(closed) == _code(absent), op
        assert "handbook" not in closed.text and "paused" not in closed.text


def test_a_live_or_native_source_refuses_what_does_not_apply(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a `live` registration takes a refresh request though it stores nothing,
    when a native source takes a pause, or when a pause carries an item change into a
    worker source."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-refusals"))
    _store(_registration(org, name="lookup", mode="live"))
    seed_source(ch_client, org, TEAM)
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    at = {"org": org, "namespace": TEAM}
    live = _post(base, admin, "knowledge.source.sync_now", {**at, "name": "lookup"})
    assert _code(live) == (422, "BAD_CONFIG"), live.text[:300]
    assert live.json()["detail"]["message"] == "a live source stores nothing to refresh"
    assert _requested(ch_client, org, TEAM, "lookup") == ""
    native = _post(base, admin, "knowledge.source.update", {**at, "name": NATIVE, "paused": True})
    assert _code(native) == (422, "BAD_CONFIG"), native.text[:300]
    assert native.json()["detail"]["message"] == "paused: only a worker source is paused"
    before = _version(ch_client, org, TEAM, "lookup")
    for change in (
        {"add_items": [{"type": "file", "id": "f1"}]},
        {"remove_links": ["https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOp"]},
        {"include": ["pdf"]},
        {"mine_decisions": False},
        {"mine_decisions": True},
    ):
        mixed = _post(
            base,
            admin,
            "knowledge.source.update",
            {**at, "name": "lookup", "paused": True, **change},
        )
        assert _code(mixed) == (422, "SOURCE_WORKER_OWNED"), (change, mixed.text[:300])
    assert _version(ch_client, org, TEAM, "lookup") == before
    # A `live` registration stores nothing, so its pause says `none`.
    paused = _post(base, admin, "knowledge.source.update", {**at, "name": "lookup", "paused": True})
    assert paused.status_code == 200 and paused.json()["copies"] == "none", paused.text[:300]


# The sync pass in this process, on the stores the server under test uses. The worker
# channel is a recording stand-in, and so are the reads a turn makes of the owner's
# directory standing, the collection's approval and the owner's worker account, which a
# deployment keeps under its sign-in and its Postgres authority; the registry, the sync
# states, the leases, the mirror and the documents are the real ones.


class _Channel:
    """A worker channel that records each request and answers each resource's text."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        # Set by a test that holds a read: the request waits for `release`.
        self.entered: asyncio.Event | None = None
        self.release: asyncio.Event | None = None
        # Whether the turn's last read of the registration found it paused or gone, and
        # the requests that started after such a read.
        self.read_paused = False
        self.after_pause: list[tuple[str, str]] = []
        # Set at every request's start, for a test that waits for one.
        self.asked: asyncio.Event | None = None
        # A resource's text when it is not the default one.
        self.texts: dict[str, str] = {}
        # The ids the server named as changed, answered to the next watch call and then
        # dropped, as the source worker drops them; `watches` counts the calls.
        self.changed: tuple[str, ...] = ()
        self.watches = 0

    async def watch(self, account: Any, *, require_current: Any, **_asked: Any) -> Any:
        from server.knowledge.app.mcp_worker_read import WorkerWatch

        self.watches += 1
        named, self.changed = self.changed, ()
        assert await require_current() == account
        return WorkerWatch(
            status="ok",
            request_id=uuid.uuid4(),
            watching=True,
            resumed=True,
            changed=list(named),
            list_changed=False,
        )

    async def _answer(self, op: str, scope: Any, require_current: Any) -> str:
        self.calls.append((op, scope.resource_id))
        if self.read_paused:
            self.after_pause.append((op, scope.resource_id))
        if self.asked is not None:
            self.asked.set()
        if self.entered is not None and self.release is not None:
            self.entered.set()
            await self.release.wait()
        await require_current()
        return self.texts.get(scope.resource_id, f"text of {scope.resource_id}")

    async def copy(self, scope: Any, *, require_current: Any) -> Any:
        from server.knowledge.app.mcp_worker_read import WorkerDocument, WorkerReading

        text = await self._answer("copy", scope, require_current)
        document = WorkerDocument(
            resource_id=scope.resource_id,
            title=f"title {scope.resource_id}",
            text=text,
            revision="r1",
            source_link=None,
            mime_type="text/plain",
        )
        return WorkerReading(
            status="ok",
            request_id=uuid.uuid4(),
            fetched_at=int(time.time()),
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            document=document,
        )

    async def check_access(self, scope: Any, *, require_current: Any) -> Any:
        from server.knowledge.app.mcp_worker_read import WorkerAccess

        text = await self._answer("check", scope, require_current)
        return WorkerAccess(
            status="ok",
            request_id=uuid.uuid4(),
            fetched_at=int(time.time()),
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            document=None,
        )

    def reads(self) -> list[str]:
        return sorted(resource for op, resource in self.calls if op == "copy")


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> _Channel:
    """The stand-ins installed where the turn reads them, and the settings of a deployment
    that keeps worker copies."""
    from server.knowledge.app import connected_accounts, source_sync_worker
    from server.knowledge.app.mcp_worker_authority import CurrentConnection
    from server.knowledge.app.mcp_worker_protected import LiveSourceDirectory
    from server.knowledge.domain.mcp_worker_source import ReaderConnection, worker_copied
    from server.knowledge.store import sources
    from server.settings import settings

    worker = _Channel()

    async def source(org: str, namespace: str, name: str) -> Any:
        found = await sources.get_source(org, namespace, name)
        worker.read_paused = found is None or not worker_copied(found)
        return found

    async def connection(org: str, namespace: str, owner: str, wid: UUID, cid: UUID) -> Any:
        return CurrentConnection(ReaderConnection(owner, wid, cid, 9, "b" * 64), True)

    async def approval(*_key: Any) -> int:
        return 7

    async def standing(*_who: Any) -> None:
        return None

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject]

    directory = LiveSourceDirectory(
        source=source,
        connection=connection,
        enrollment=AsyncMock(return_value=None),
        worker=lambda _worker_id: worker,
        worker_approval=approval,
        fence_delivery=AsyncMock(),
        owner_standing=connected_accounts.worker_owner_standing,
    )
    monkeypatch.setattr(source_sync_worker, "current_directory", lambda: directory)
    monkeypatch.setattr(
        source_sync_worker, "current_routes", lambda: SimpleNamespace(permits=lambda *_: True)
    )
    monkeypatch.setattr(connected_accounts, "_standing", standing)
    monkeypatch.setattr(connected_accounts.aliases, "verified_spellings", spellings)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(settings, "knowledge_source_worker_copy_concurrency", 1)
    return worker


def _owner_writes(ch_client: Any, org: str) -> None:
    """The owner's writer grant in the namespace, which every turn reads."""
    ch_client.insert(
        "loom.namespace_grants",
        [[org, TEAM, OWNER, "writer", "ada", 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )


async def _connected(work: Any) -> Any:
    """`work()` with this process's ClickHouse client connected, as a worker's is, on the
    loop `asyncio.run` gives it. Under the Postgres authority the work opens this
    process's Postgres pool on that loop (the sources lease's lock, the document heads),
    and the pool is closed before the loop ends. It is kept in a registry of its own:
    `pg.close_pool()` refuses while another loop holds a pool, and a test that ran
    before may have left one on the loop the tests share."""
    from server.core import pg
    from server.core.ch import get_client

    ch = get_client()
    with pytest.MonkeyPatch.context() as own:
        if pg.enabled():
            for registry in ("_pools", "_opening", "_closing"):
                own.setattr(pg, registry, weakref.WeakKeyDictionary())
        await ch.connect()
        try:
            return await work()
        finally:
            await ch.disconnect()
            if pg.enabled():
                await pg.close_pool()
                assert not pg._pools and not pg._closing, "the pool outlives its loop"


async def _pass(org: str) -> Any:
    from server.knowledge.app import source_sync

    return await source_sync.run_sync(org=org, namespace=TEAM)


def test_a_requested_refresh_reads_every_selected_resource_once(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a refresh request leaves a `snapshot` copy unread, when a pass the
    document bound cuts clears the request or the next pass reads a resource again, when
    the complete turn leaves the request waiting, or when a paused source takes a turn."""
    from server.settings import settings

    base = control_plane_url
    org = worker_source_org(unique_org("wsc-refresh"))
    _store(_registration(org))
    _owner_writes(ch_client, org)
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    at = {"org": org, "namespace": TEAM, "name": "handbook"}

    async def passes(n: int) -> None:
        for _ in range(n):
            await _pass(org)

    # The first pass copies every resource; a second finds nothing due.
    asyncio.run(_connected(lambda: passes(2)))
    assert channel.reads() == sorted(RESOURCES)
    channel.calls.clear()
    asked = _post(base, admin, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    stamp = _requested(ch_client, org, TEAM, "handbook")
    assert stamp
    # Two documents a pass: the first pass is cut and keeps the request.
    monkeypatch.setattr(settings, "knowledge_source_mirror_documents_per_pass", 2)
    asyncio.run(_connected(lambda: passes(1)))
    assert len(channel.reads()) == 2
    assert _requested(ch_client, org, TEAM, "handbook") == stamp
    asyncio.run(_connected(lambda: passes(1)))
    assert channel.reads() == sorted(RESOURCES)
    # The turn that reached the last resource was complete: the request is cleared, and
    # a further pass reads nothing.
    asyncio.run(_connected(lambda: passes(2)))
    assert channel.reads() == sorted(RESOURCES)
    assert _requested(ch_client, org, TEAM, "handbook") == ""

    # Paused, the source takes no turn and no request reaches the worker.
    paused = _post(base, admin, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200 and paused.json()["copies"] == "kept", paused.text[:300]
    channel.calls.clear()
    asyncio.run(_connected(lambda: passes(2)))
    assert channel.calls == []
    # Its stored copies stay stored, and a removal says they are being removed.
    removed = _post(base, admin, "knowledge.source.remove", {**at, "confirm": "handbook"})
    assert removed.status_code == 200 and removed.json()["copies"] == "retiring", removed.text


def test_a_paused_registered_source_takes_no_turn_and_calls_no_upstream(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
) -> None:
    """Fails when a pass over a paused registration sends the worker any request, or
    records a turn for it; resumed, the same source is read on the next pass."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-no-turn"))
    _store(_registration(org, paused=True))
    _owner_writes(ch_client, org)

    async def passes(n: int) -> None:
        for _ in range(n):
            await _pass(org)

    asyncio.run(_connected(lambda: passes(2)))
    assert channel.calls == []
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    shown = _entry(base, admin, org, TEAM, "handbook")
    assert shown["paused"] is True and shown["worker"]["last_synced_at"] == ""
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    resumed = _post(base, admin, "knowledge.source.update", {**at, "paused": False})
    assert resumed.status_code == 200, resumed.text[:300]
    asyncio.run(_connected(lambda: passes(1)))
    assert channel.reads() == sorted(RESOURCES)
    assert _entry(base, admin, org, TEAM, "handbook")["worker"]["status"] == "ok"


def _copies(ch_client: Any, org: str, source_id: str) -> list[tuple[Any, ...]]:
    """The live copies of the registration, each with its text's digest and its time."""
    return list(
        ch_client.query(
            "SELECT source_uri, content_sha256, ingested_at FROM loom.documents FINAL "
            "WHERE org = {org:String} AND has(tags, {tag:String}) AND superseded_at IS NULL "
            "ORDER BY source_uri",
            parameters={"org": org, "tag": f"source-id:{source_id}"},
        ).result_rows
    )


def test_a_pause_lands_in_the_middle_of_a_turn(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, after a pause another replica wrote while a turn was inside a read,
    the turn starts another request, writes the read's document or its state, or retires
    or changes a stored copy; and, over a hundred alternations of pause and resume
    against a looping pass, when any request starts after the turn read the pause."""
    from server.knowledge.domain.mcp_worker_source import decode_worker_source
    from server.knowledge.store import sources
    from server.settings import settings

    base = control_plane_url
    org = worker_source_org(unique_org("wsc-chaos"))
    row = _registration(org)
    _store(row)
    _owner_writes(ch_client, org)
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    asyncio.run(_connected(lambda: _pass(org)))
    stored = _copies(ch_client, org, row.source_id)
    assert len(stored) == len(RESOURCES) and channel.reads() == sorted(RESOURCES)
    asked = _post(base, admin, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    stamp = _requested(ch_client, org, TEAM, "handbook")
    channel.calls.clear()

    async def paused_inside_a_read() -> None:
        channel.entered, channel.release = asyncio.Event(), asyncio.Event()
        turn = asyncio.create_task(_pass(org))
        await asyncio.wait_for(channel.entered.wait(), 60)
        # The server under test is the second replica: its handler writes the pause.
        paused = await asyncio.to_thread(
            _post, base, admin, "knowledge.source.update", {**at, "paused": True}
        )
        assert paused.status_code == 200, paused.text[:300]
        channel.release.set()
        await asyncio.wait_for(turn, 120)
        channel.entered = channel.release = None

    asyncio.run(_connected(paused_inside_a_read))
    # The read in flight finished and no request followed it.
    assert len(channel.calls) == 1 and channel.after_pause == []
    # No write followed the pause: the copies are as they were and the request still waits.
    assert _copies(ch_client, org, row.source_id) == stored
    assert _requested(ch_client, org, TEAM, "handbook") == stamp
    assert _entry(base, admin, org, TEAM, "handbook")["paused"] is True

    # A hundred alternations against a looping pass. Every pass over the resumed source
    # checks each stored copy (the stale window is zero), so each resume lets a request
    # start: the pause that follows is written once one has, and the resume after it
    # once a pass has ended.
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 0)
    channel.calls.clear()

    async def alternations() -> int:
        held = await sources.get_source(org, TEAM, "handbook")
        assert held is not None
        config, selection = decode_worker_source(held)
        channel.asked, ended = asyncio.Event(), asyncio.Event()
        done = False
        seen = 0

        async def looping() -> None:
            while not done:
                await _pass(org)
                ended.set()

        loop = asyncio.create_task(looping())
        for i in range(100):
            flag = i % 2 == 1  # resumed first: the source was left paused above
            moved = ended if flag else channel.asked
            moved.clear()
            await sources.insert_worker_registration(
                _registration_of(held, config.model_copy(update={"paused": flag}), selection)
            )
            await asyncio.wait_for(moved.wait(), 120)
            seen += 1
        done = True
        await asyncio.wait_for(loop, 120)
        channel.asked = None
        return seen

    assert asyncio.run(_connected(alternations)) == 100
    # Every resume let a request start, and none started after the turn read a pause.
    assert len(channel.calls) >= 50
    assert channel.after_pause == []
    assert len(_copies(ch_client, org, row.source_id)) == len(RESOURCES)


def _registration_of(held: Any, config: Any, selection: Any) -> Any:
    """The next version of the registration `held`, holding `config`."""
    import dataclasses

    from server.knowledge.domain.mcp_worker_source import encode_worker_source

    row = encode_worker_source(
        org=held.org,
        namespace=held.namespace,
        name=held.name,
        source_id=UUID(held.source_id),
        owner=held.owner_subject,
        config=config,
        selection=selection,
    )
    return dataclasses.replace(row, created_at=held.created_at, created_by=held.created_by)


# A replaced selection. The preview and the registration run in this process against
# the real registry, sources lease, mirror and documents. What a deployment keeps under
# its sign-in and its Postgres authority is a stand-in: the caller's verified subject,
# the routes file, the collection's approval, the caller's worker account and the
# authority transaction. The selection proof is answered by a recording worker channel.

_REALM = "c" * 64


class _Proof:
    """A worker that confirms every identity of a selection, after the authority check
    each proof makes before it."""

    def __init__(self) -> None:
        self.checked: list[Any] = []

    @contextlib.asynccontextmanager
    async def selection_proof(self) -> Any:
        from server.knowledge.app.mcp_worker_read import WorkerReadRefused

        async def check(scope: Any, *, require_current: Any) -> None:
            if await require_current() != scope:
                raise WorkerReadRefused("denied")
            self.checked.append(scope)

        yield check


class _Setup:
    """Who calls the two setup operations, and the proof channel that answers them."""

    def __init__(self) -> None:
        self.caller = OWNER
        self.proof = _Proof()

    async def preview(self, body: dict[str, Any]) -> Any:
        from server.knowledge.api.models_worker_setup import WorkerPreviewInput
        from server.knowledge.app.mcp_worker_setup_preview import handle_worker_preview

        return await handle_worker_preview(WorkerPreviewInput(**body))

    async def register(self, body: dict[str, Any], previewed: Any) -> Any:
        from server.knowledge.api.models_worker_setup import WorkerRegisterInput
        from server.knowledge.app.mcp_worker_setup_register import handle_worker_register

        sent = {**body, "fingerprint": previewed.fingerprint, "evidence": previewed.evidence}
        return await handle_worker_register(WorkerRegisterInput(**sent))

    async def replace(self, body: dict[str, Any]) -> tuple[Any, Any]:
        """A preview and its registration, both answers."""
        previewed = await self.preview(body)
        assert previewed.status == "ok", previewed
        return previewed, await self.register(body, previewed)


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch, channel: _Channel) -> _Setup:
    """The stand-ins installed where the two handlers read them: every collection
    approves every mode and team reads at generation 7, and every caller's account is
    active at generation 9 in one resource realm, as `_registration` writes them."""
    from server.auth.jwt import AuthInfo
    from server.knowledge.app import mcp_worker_setup_preview as preview
    from server.knowledge.app import mcp_worker_setup_register as register
    from server.knowledge.app import mcp_worker_setup_source as source
    from server.knowledge.store.pg_mcp_worker_approvals import (
        LIVE,
        REFRESH,
        SNAPSHOT,
        WorkerApproval,
    )
    from server.knowledge.store.pg_mcp_worker_enrollment import AccountState
    from server.operations.base import Role
    from server.settings import settings

    held = _Setup()
    routes = SimpleNamespace(get=lambda _worker: held.proof, permits=lambda *_: True)

    def auth() -> Any:
        return AuthInfo(
            subject=held.caller,
            org="-",
            namespaces=(TEAM,),
            roles=(Role.WRITER,),
            is_service_account=False,
            session_id="session",
            agent_principal="agent:assistant",
        )

    async def writer(_auth: Any, _org: str, _namespace: str) -> str:
        return held.caller

    async def approval(*_key: Any, **_lock: Any) -> Any:
        return WorkerApproval(7, LIVE | SNAPSHOT | REFRESH, True, True)

    async def account(*_key: Any, **_lock: Any) -> Any:
        return "b" * 64, AccountState(9, True, _REALM)

    @contextlib.asynccontextmanager
    async def transaction(org: str, namespace: str) -> Any:
        yield SimpleNamespace(org=org, namespace=namespace)

    for module in (preview, register, source):
        monkeypatch.setattr(module, "require_worker_writer", writer, raising=False)
        monkeypatch.setattr(module, "current_routes", lambda: routes, raising=False)
    for module in (preview, register):
        monkeypatch.setattr(module, "current_auth", auth)
    monkeypatch.setattr(source.approvals, "current", approval)
    monkeypatch.setattr(source.approvals, "current_on", approval)
    monkeypatch.setattr(source.accounts, "current_reader_account", account)
    monkeypatch.setattr(source.accounts, "reader_account_on", account)
    monkeypatch.setattr(source.row_lock, "scope_transaction", transaction)
    monkeypatch.setattr(source.row_lock, "allow_idle", AsyncMock())
    monkeypatch.setattr(source, "namespace_erasing", AsyncMock(return_value=False))
    monkeypatch.setattr(settings, "knowledge_source_worker_team_reads_enabled", True)
    return held


def _body(org: str, ids: tuple[str, ...], row: Any, **fields: Any) -> dict[str, Any]:
    """A setup request that replaces the selection of the registration `row` with `ids`,
    every other field the registration's own unless `fields` says otherwise."""
    from server.knowledge.domain.mcp_worker_source import decode_worker_source

    config, _ = decode_worker_source(row)
    body: dict[str, Any] = {
        "org": org,
        "namespace": TEAM,
        "name": row.name,
        "worker_id": str(config.worker_id),
        "profile_digest": config.profile_digest,
        "connection_id": str(config.owner_connection_id),
        "mode": config.mode,
        "team_access": config.reader_policy == "current_team_access",
        "selection": [{"type": "resource", "id": i} for i in ids],
        "replaces": row.source_id,
    }
    if config.interval_seconds is not None:
        body["interval_seconds"] = config.interval_seconds
    return body | fields


async def _held(org: str, name: str = "handbook") -> Any:
    """The registry's active row of the source, its registration and its selected ids."""
    from server.knowledge.domain.mcp_worker_source import decode_worker_source
    from server.knowledge.store import sources

    row = await sources.get_source(org, TEAM, name)
    assert row is not None
    config, selection = decode_worker_source(row)
    return row, config, tuple(item.id for item in selection)


def _uri(row: Any, resource: str) -> str:
    from server.knowledge.domain.mcp_identity import resource_uri

    return resource_uri(row.source_id, resource)


def _copied(ch_client: Any, org: str, base: str, mint_test_token: Any) -> Any:
    """A fresh org whose registration `handbook` holds a copy of each of its three
    resources: the row, and the administrator's token."""
    row = _registration(org)
    _store(row)
    _owner_writes(ch_client, org)
    asyncio.run(_connected(lambda: _pass(org)))
    assert len(_copies(ch_client, org, row.source_id)) == len(RESOURCES)
    return row, mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")


def test_a_replaced_selection_keeps_the_source_id_and_the_kept_copies(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when a replacement mints a new source id, moves the registration's creation
    time, leaves the selection generation where it was, proves the selection for another
    id or generation, or when the turn that follows reads a kept resource again or
    writes its copy anew."""
    org = worker_source_org(unique_org("wsc-replace"))
    row, _admin = _copied(ch_client, org, control_plane_url, mint_test_token)
    before = {c[0]: c for c in _copies(ch_client, org, row.source_id)}
    kept = ("doc:two", "doc:three", "doc:four")

    async def replaced() -> Any:
        was, _, _ = await _held(org)
        previewed, registered = await setup.replace(_body(org, kept, row))
        now, config, selected = await _held(org)
        channel.calls.clear()
        await _pass(org)
        return was, previewed, registered, now, config, selected

    was, previewed, registered, now, config, selected = asyncio.run(_connected(replaced))
    assert (previewed.adds, previewed.removes, previewed.keeps) == (1, 1, 2)
    assert (previewed.retiring, previewed.team_links_end) == (1, False)
    assert {(s.source_id, s.selection_generation) for s in setup.proof.checked} == {
        (UUID(row.source_id), 2)
    }
    assert registered.status == "ok", registered
    assert (str(registered.source_id), registered.name) == (row.source_id, "handbook")
    assert (registered.copies, registered.retiring) == ("retiring", 1)
    assert (now.source_id, now.created_at, now.created_by) == (
        was.source_id,
        was.created_at,
        was.created_by,
    )
    assert now.version > was.version and selected == kept
    assert (config.selection_generation, config.paused) == (2, False)
    # The turn after it asks the worker for the added resource alone, and the copies of
    # the two kept resources are the rows they were.
    assert channel.calls == [("copy", "doc:four")]
    after = {c[0]: c for c in _copies(ch_client, org, row.source_id)}
    assert set(after) == {_uri(row, i) for i in kept}
    for resource in ("doc:two", "doc:three"):
        assert after[_uri(row, resource)] == before[_uri(row, resource)]


def test_removed_resources_are_retired_by_the_next_turn_and_nothing_else(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when the turn after a replacement leaves the copy of a removed resource
    stored, or retires a kept copy or a copy another source of the same mirror holds of
    the same resource ids."""
    org = worker_source_org(unique_org("wsc-retire"))
    other = _registration(org, name="manual")
    _store(other)
    row, _admin = _copied(ch_client, org, control_plane_url, mint_test_token)
    before = _copies(ch_client, org, row.source_id)
    theirs = _copies(ch_client, org, other.source_id)
    assert len(theirs) == len(RESOURCES)

    async def replaced() -> Any:
        _, registered = await setup.replace(_body(org, ("doc:two",), row))
        await _pass(org)
        await _pass(org)
        return registered

    registered = asyncio.run(_connected(replaced))
    assert (registered.status, registered.copies, registered.retiring) == ("ok", "retiring", 2)
    kept = [c for c in before if c[0] == _uri(row, "doc:two")]
    assert _copies(ch_client, org, row.source_id) == kept
    assert _copies(ch_client, org, other.source_id) == theirs


def test_a_copy_outside_the_selection_is_not_served_after_the_next_turn(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when, after the turn that follows a replacement, a removed resource's
    document still has live chunks a search can find, or a kept one lost them."""
    from server.knowledge.app import mirrors
    from server.knowledge.domain.sources import source_id_tag
    from server.knowledge.store import sources

    org = worker_source_org(unique_org("wsc-served"))
    row, _admin = _copied(ch_client, org, control_plane_url, mint_test_token)

    async def searchable() -> set[str]:
        mirror = await mirrors.live_mirror(org, TEAM)
        found = await sources.source_revisions(org, mirror, source_id_tag(row.source_id))
        return {copy["source_uri"] for copy in found}

    async def replaced() -> tuple[set[str], set[str]]:
        was = await searchable()
        _, registered = await setup.replace(_body(org, ("doc:one", "doc:three"), row))
        assert registered.status == "ok", registered
        await _pass(org)
        return was, await searchable()

    was, now = asyncio.run(_connected(replaced))
    assert was == {_uri(row, i) for i in RESOURCES}
    assert now == {_uri(row, "doc:one"), _uri(row, "doc:three")}


def test_added_resources_are_read_on_the_next_turn(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when the turn after a replacement leaves an added resource without a copy,
    or reads it again on the turn after."""
    org = worker_source_org(unique_org("wsc-added"))
    row, _admin = _copied(ch_client, org, control_plane_url, mint_test_token)
    wider = (*RESOURCES, "doc:four", "doc:five")

    async def replaced() -> Any:
        previewed, registered = await setup.replace(_body(org, wider, row))
        channel.calls.clear()
        await _pass(org)
        await _pass(org)
        return previewed, registered

    previewed, registered = asyncio.run(_connected(replaced))
    assert (previewed.adds, previewed.removes, previewed.keeps) == (2, 0, 3)
    assert (registered.status, registered.copies, registered.retiring) == ("ok", "kept", 0)
    assert channel.calls == [("copy", "doc:four"), ("copy", "doc:five")]
    stored = {c[0] for c in _copies(ch_client, org, row.source_id)}
    assert stored == {_uri(row, i) for i in wider}


def test_a_registration_changed_since_the_preview_is_stale(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when a replacement previewed before the source was paused, or before
    another replacement landed, is written: the row would lose the pause, or the
    selection of the replacement that landed."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-stale"))
    row = _registration(org)
    _store(row)
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    first, second = _body(org, ("doc:one",), row), _body(org, ("doc:two",), row)

    async def paused_between() -> Any:
        previewed = await setup.preview(first)
        assert previewed.status == "ok", previewed
        paused = await asyncio.to_thread(
            _post, base, admin, "knowledge.source.update", {**at, "paused": True}
        )
        assert paused.status_code == 200, paused.text[:300]
        version = (await _held(org))[0].version
        refused = await setup.register(first, previewed)
        return refused, version, await _held(org)

    refused, version, (now, config, selected) = asyncio.run(_connected(paused_between))
    assert refused.model_dump(exclude_none=True) == {"status": "stale"}
    assert now.version == version and selected == RESOURCES
    assert (config.selection_generation, config.paused) == (1, True)

    async def replaced_between() -> Any:
        one, other = await setup.preview(first), await setup.preview(second)
        assert (one.status, other.status) == ("ok", "ok")
        landed = await setup.register(second, other)
        version = (await _held(org))[0].version
        refused = await setup.register(first, one)
        return landed, refused, version, await _held(org)

    landed, refused, version, (now, config, selected) = asyncio.run(_connected(replaced_between))
    assert landed.status == "ok", landed
    assert refused.model_dump(exclude_none=True) == {"status": "stale"}
    assert now.version == version and selected == ("doc:two",)
    assert (config.selection_generation, config.paused) == (2, True)


def test_a_replacement_registered_twice_writes_one_version(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when the same registration sent again writes a second version, advances the
    generation again, or answers anything but what the first answered."""
    org = worker_source_org(unique_org("wsc-twice"))
    row, _admin = _copied(ch_client, org, control_plane_url, mint_test_token)
    body = _body(org, ("doc:one", "doc:two"), row)

    async def twice() -> Any:
        previewed, first = await setup.replace(body)
        version = (await _held(org))[0].version
        second = await setup.register(body, previewed)
        return first, second, version, await _held(org)

    first, second, version, (now, config, selected) = asyncio.run(_connected(twice))
    assert first.status == "ok" and (first.copies, first.retiring) == ("retiring", 1)
    assert second == first
    assert now.version == version and config.selection_generation == 2
    assert selected == ("doc:one", "doc:two")


def test_a_preview_for_another_owners_source_reads_as_missing(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when a caller who does not own the registration, an administrator of the
    namespace included, is answered anything but what an id that names no source gets,
    when the proof asks the worker anything for such a request, or when a registration
    for it writes a version."""
    org = worker_source_org(unique_org("wsc-missing"))
    row = _registration(org)
    _store(row)
    seed_source(ch_client, org, TEAM)
    body = _body(org, ("doc:one",), row)

    async def previews() -> Any:
        owned = await setup.preview(body)
        version = (await _held(org))[0].version
        setup.proof.checked.clear()
        missing = await setup.preview({**body, "replaces": str(uuid.uuid4())})
        unnamed = await setup.preview({**body, "name": "absent"})
        native = await setup.preview({**body, "name": NATIVE})
        setup.caller = "ada"
        theirs = await setup.preview(body)
        written = await setup.register(body, owned)
        return owned, missing, unnamed, native, theirs, written, version, await _held(org)

    owned, missing, unnamed, native, theirs, written, version, held = asyncio.run(
        _connected(previews)
    )
    assert owned.status == "ok", owned
    assert missing.model_dump(exclude_none=True) == {"status": "denied"}
    assert theirs == missing and unnamed == missing and native == missing
    assert setup.proof.checked == []
    assert written.model_dump(exclude_none=True) == {"status": "denied"}
    assert held[0].version == version and held[2] == RESOURCES


def test_a_grant_of_the_old_generation_is_refused_after_the_change(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when a stored copy's read grant bound to the selection generation before a
    replacement is confirmed after it: the grant names a selection that no longer
    exists. A grant of the current generation is confirmed."""
    from server.knowledge.app import source_sync_worker
    from server.knowledge.app.mcp_worker_authority import (
        CurrentRead,
        ReaderStanding,
        RequestedResource,
    )
    from server.knowledge.app.mcp_worker_proof import confirm_stored_read
    from server.knowledge.app.mcp_worker_read import WorkerReadRefused
    from server.knowledge.domain.mcp_identity import resource_digest
    from server.knowledge.domain.mcp_worker_permissions import StoredCopyRevision

    org = worker_source_org(unique_org("wsc-grant"))
    row = _registration(org)
    _store(row)
    _owner_writes(ch_client, org)
    directory = source_sync_worker.current_directory()
    assert directory is not None

    async def standing(_request: Any) -> Any:
        return ReaderStanding(OWNER)

    read = CurrentRead(
        RequestedResource(org, TEAM, "handbook", "doc:two"),
        standing,
        directory.source,
        directory.connection,
        directory.enrollment,
        directory.worker_approval,
        directory.owner_standing,
        purpose="stored",
    )
    text = hashlib.sha256(b"text of doc:two").hexdigest()

    async def confirmed(generation: int) -> Any:
        revision = StoredCopyRevision(
            org, TEAM, UUID(row.source_id), generation, resource_digest("doc:two"),
            uuid.uuid4(), text,
        )  # fmt: skip

        async def current() -> Any:
            return revision

        return await confirm_stored_read(
            channel=channel, current=read, revision=current, max_age_seconds=60
        )

    async def grants() -> tuple[Any, str, Any]:
        before = await confirmed(1)
        _, registered = await setup.replace(_body(org, ("doc:two", "doc:three"), row))
        assert registered.status == "ok", registered
        channel.calls.clear()
        try:
            await confirmed(1)
            refused = ""
        except WorkerReadRefused as refusal:
            refused = refusal.reason
        return before, refused, await confirmed(2)

    before, refused, after = asyncio.run(_connected(grants))
    assert before.confirmed_revision.selection_generation == 1
    assert refused == "denied"
    assert after.confirmed_revision.selection_generation == 2
    # The refused grant reached no worker: only the current one's check did.
    assert channel.calls == [("check", "doc:two")]


def test_a_team_sources_members_link_again_after_a_replacement(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when a member's link made for the selection before a replacement still
    reads after it, when the preview does not say the links end, or when a link made
    for the new selection does not read."""
    from server.knowledge.app.mcp_worker_authority import (
        CurrentConnection,
        CurrentRead,
        ReaderEnrollment,
        ReaderStanding,
        RequestedResource,
    )
    from server.knowledge.app.mcp_worker_read import WorkerReadRefused
    from server.knowledge.domain.mcp_worker_source import ReaderConnection
    from server.knowledge.store import sources

    org = worker_source_org(unique_org("wsc-team"))
    row = _registration(org, mode="live", reader_policy="current_team_access")
    _store(row)
    member, account = "mia", UUID(int=8)
    link = {"generation": 1}

    async def standing(_request: Any) -> Any:
        return ReaderStanding(member)

    async def connection(_org: str, _ns: str, owner: str, wid: UUID, cid: UUID) -> Any:
        return CurrentConnection(ReaderConnection(owner, wid, cid, 9, "b" * 64), True, _REALM)

    async def enrollment(*_key: Any) -> Any:
        return ReaderEnrollment(link["generation"], account, 9, 1)

    async def approval(*_key: Any) -> int:
        return 7

    read = CurrentRead(
        RequestedResource(org, TEAM, "handbook", "doc:two"),
        standing,
        sources.get_source,
        connection,
        enrollment,
        approval,
        AsyncMock(return_value=True),
    )

    async def linked() -> str:
        try:
            scope = await read.resolve()
        except WorkerReadRefused as refusal:
            return refusal.reason
        assert (scope.requester, scope.connection_id) == (member, account)
        return f"reads at {scope.selection_generation}"

    async def replaced() -> Any:
        before = await linked()
        previewed, registered = await setup.replace(_body(org, ("doc:two", "doc:four"), row))
        old = await linked()
        link["generation"] = 2
        return before, previewed, registered, old, await linked()

    before, previewed, registered, old, again = asyncio.run(_connected(replaced))
    assert before == "reads at 1"
    assert previewed.team_links_end is True and previewed.retiring == 0
    assert (registered.status, registered.copies) == ("ok", "none")
    assert old == "denied"
    assert again == "reads at 2"


@pytest.mark.parametrize(
    ("registered", "sent"),
    [
        ({}, {"mode": "live"}),
        (
            {"mode": "selected_refresh", "interval_seconds": 600},
            {"interval_seconds": 900},
        ),
        ({}, {"connection_id": str(UUID(int=44))}),
        ({"mode": "live"}, {"team_access": True}),
    ],
    ids=["mode", "interval", "connection", "team-access"],
)
def test_a_change_of_mode_is_refused(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
    registered: dict[str, Any],
    sent: dict[str, Any],
) -> None:
    """Fails when a replacement that also changes the mode, the interval, the account or
    team access is previewed: only the selection changes, and anything else is a
    removal and a new registration. The same request without the change is previewed."""
    org = worker_source_org(unique_org("wsc-shape"))
    row = _registration(org, **registered)
    _store(row)
    body = _body(org, ("doc:one",), row)

    async def previews() -> tuple[Any, Any]:
        refused = await setup.preview(body | sent)
        return refused, await setup.preview(body)

    refused, allowed = asyncio.run(_connected(previews))
    assert refused.model_dump(exclude_none=True) == {"status": "denied"}
    assert allowed.status == "ok", allowed
    assert {scope.selection_generation for scope in setup.proof.checked} == {2}


def test_a_replacement_of_a_paused_source_stays_paused_and_sweeps_after_resume(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when a replacement resumes a paused source, when a paused source takes a
    turn that retires the removed copies, or when the first turn after it is resumed
    leaves them stored."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-paused"))
    row, admin = _copied(ch_client, org, base, mint_test_token)
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    paused = _post(base, admin, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200, paused.text[:300]
    stored = _copies(ch_client, org, row.source_id)

    async def replaced() -> Any:
        _, registered = await setup.replace(_body(org, ("doc:three",), row))
        channel.calls.clear()
        await _pass(org)
        return registered, await _held(org)

    registered, (_, config, selected) = asyncio.run(_connected(replaced))
    assert (registered.status, registered.copies, registered.retiring) == ("ok", "retiring", 2)
    assert (config.selection_generation, config.paused) == (2, True)
    assert selected == ("doc:three",)
    # Paused, it takes no turn: nothing is asked and the removed copies stay stored.
    assert channel.calls == [] and _copies(ch_client, org, row.source_id) == stored
    resumed = _post(base, admin, "knowledge.source.update", {**at, "paused": False})
    assert resumed.status_code == 200, resumed.text[:300]
    asyncio.run(_connected(lambda: _pass(org)))
    kept = [c for c in stored if c[0] == _uri(row, "doc:three")]
    assert _copies(ch_client, org, row.source_id) == kept


def test_the_owner_alone_reads_the_source_id(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when list or inspect answers a registration's id or its team access to an
    administrator or a reader of the namespace, or does not answer them to its owner:
    the id is what a replacement sends, and only the owner replaces."""
    from server.core import request_work
    from server.knowledge.app import sources as source_ops

    base = control_plane_url
    org = worker_source_org(unique_org("wsc-source-id"))
    row = _registration(org)
    _store(row)
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    reader = mint_test_token(org=org, namespaces=[TEAM], roles=["viewer"], subject="rita")
    for token in (admin, reader):
        inspected = _post(base, token, "knowledge.source.inspect", at)
        assert inspected.status_code == 200, inspected.text[:300]
        for worker in (
            _entry(base, token, org, TEAM, "handbook")["worker"],
            inspected.json()["worker"],
        ):
            assert (worker["source_id"], worker["team_access"]) == (None, None)
        assert row.source_id not in inspected.text

    # The owner's view, as the handler builds it for a caller it verified as the owner.
    async def shown(owner: bool) -> Any:
        from server.knowledge.store import sources

        viewer = SimpleNamespace(
            owner=AsyncMock(return_value=owner), admin=AsyncMock(return_value=True)
        )
        request_work.begin()
        held = await sources.get_source(org, TEAM, "handbook")
        return (await source_ops._worker_registration(held, viewer, None)).worker

    theirs = asyncio.run(_connected(lambda: shown(True)))
    assert (str(theirs.source_id), theirs.team_access) == (row.source_id, False)
    others = asyncio.run(_connected(lambda: shown(False)))
    assert (others.source_id, others.team_access) == (None, None)
    assert others.worker_id == theirs.worker_id


def test_two_replacements_race_a_running_turn(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
) -> None:
    """Fails when two replacements previewed from the same registration both land, when
    the turn that held the registration before them writes a document or retires a copy
    after one landed, when the pass that follows retires the copy of a resource both
    selections hold, or leaves the copy of a resource the landed selection dropped."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-race"))
    row, admin = _copied(ch_client, org, base, mint_test_token)
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    asked = _post(base, admin, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    stamp = _requested(ch_client, org, TEAM, "handbook")
    stored = _copies(ch_client, org, row.source_id)
    selections = (("doc:one", "doc:two"), ("doc:two", "doc:three"))
    bodies = [_body(org, ids, row) for ids in selections]

    async def raced() -> Any:
        # The refresh makes every resource due: the turn waits inside its first read.
        channel.calls.clear()
        channel.entered, channel.release = asyncio.Event(), asyncio.Event()
        turn = asyncio.create_task(_pass(org))
        await asyncio.wait_for(channel.entered.wait(), 60)
        previews = [await setup.preview(body) for body in bodies]
        assert [p.status for p in previews] == ["ok", "ok"]
        answers = await asyncio.gather(
            *(setup.register(body, p) for body, p in zip(bodies, previews, strict=True))
        )
        channel.release.set()
        await asyncio.wait_for(turn, 120)
        channel.entered = channel.release = None
        return answers, await _held(org)

    answers, (_, config, selected) = asyncio.run(_connected(raced))
    assert sorted(a.status for a in answers) == ["ok", "stale"]
    landed = selections[[a.status for a in answers].index("ok")]
    assert selected == landed and config.selection_generation == 2
    # The turn that read the registration before the change wrote nothing after it, no
    # document, no retirement and no state: every copy is the row it was, and the
    # request it served still waits.
    assert _copies(ch_client, org, row.source_id) == stored
    assert _requested(ch_client, org, TEAM, "handbook") == stamp
    # The pass that follows sweeps: the dropped resource's copy goes, and the copies of
    # the resources the landed selection holds are the rows they were, never retired
    # and written again.
    asyncio.run(_connected(lambda: _pass(org)))
    after = _copies(ch_client, org, row.source_id)
    assert after == [c for c in stored if c[0] in {_uri(row, i) for i in landed}]


def test_a_crash_between_the_registration_and_its_first_turn(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    setup: _Setup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn that stops inside the sweep records the generation as swept, so
    the copies it did not reach stay stored, or when the next turn does not retire them
    and record it."""
    from server.knowledge.app import mirrors, source_sync, source_sync_worker

    org = worker_source_org(unique_org("wsc-crash"))
    row, _admin = _copied(ch_client, org, control_plane_url, mint_test_token)
    retire = source_sync.retire
    retired: list[str] = []

    async def crashing(src: Any, uri: str) -> bool:
        if retired:
            raise RuntimeError("the process stopped inside the sweep")
        retired.append(uri)
        return await retire(src, uri)

    async def swept() -> Any:
        held, _, _ = await _held(org)
        mirror = await mirrors.live_mirror(org, TEAM)
        state = await source_sync.mirror_state(held, mirror)
        return state.get("detail", "")

    async def crashed() -> tuple[Any, str]:
        _, registered = await setup.replace(_body(org, ("doc:three",), row))
        monkeypatch.setattr(source_sync_worker.sync, "retire", crashing)
        await _pass(org)
        return registered, await swept()

    registered, detail = asyncio.run(_connected(crashed))
    assert (registered.status, registered.retiring) == ("ok", 2)
    # One removed copy went before the stop; the other is still stored, and the state
    # records no swept generation.
    assert len(retired) == 1
    assert len(_copies(ch_client, org, row.source_id)) == 2
    assert source_sync_worker._SWEPT not in detail
    monkeypatch.setattr(source_sync_worker.sync, "retire", retire)

    async def next_turn() -> str:
        await _pass(org)
        return await swept()

    detail = asyncio.run(_connected(next_turn))
    assert {c[0] for c in _copies(ch_client, org, row.source_id)} == {_uri(row, "doc:three")}
    assert f'"{source_sync_worker._SWEPT}": 2' in detail
