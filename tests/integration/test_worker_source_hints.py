"""Change notices for a registered worker source, against a real ClickHouse and a running
server: a resource its server named as changed is read at the next pass, the time of that
early read is answered to the registration's owner and a namespace administrator alone,
and the time stays in the namespace's sync state until a state write without it.

The sync pass runs in this process on the stores the server under test uses, with the
recording worker channel and the stand-ins of `test_worker_source_controls.py`."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from tests.integration._resources import unique_org
from tests.integration._source_states import stored_detail
from tests.integration.test_worker_source_controls import (
    RESOURCES,
    TEAM,
    _Channel,
    _connected,
    _entry,
    _owner_writes,
    _pass,
    _post,
    _registration,
    _store,
    _uri,
)
from tests.integration.test_worker_source_controls import channel as channel  # the fixture

_NEW_TEXT = "The tide table hangs in the harbour office from the first of the month."


def _refreshed(org: str) -> Any:
    """A registration that reads each resource once a day, its owner a writer. It was
    added an hour ago, so its `created_at`, which every reader is shown, never falls in
    the second of a pass's hint time."""
    row = dataclasses.replace(
        _registration(org, mode="selected_refresh", interval_seconds=86400),
        created_at=datetime.now(UTC) - timedelta(hours=1),
    )
    _store(row)
    return row


def _hinted(ch_client: Any, org: str) -> str:
    return str(stored_detail(ch_client, org, TEAM, "handbook").get("hinted_at") or "")


async def _passes(org: str, n: int = 1) -> None:
    for _ in range(n):
        await _pass(org)


def test_a_notice_refreshes_the_stored_copy_end_to_end(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
) -> None:
    """Fails when the copy of a resource its server named as changed still holds the old
    text one pass later, when the new text has no chunks for a search to read, when a
    resource the server did not name is read, or when the old revision stays live."""
    from server.knowledge.app import mirrors
    from server.knowledge.domain.sources import source_id_tag
    from server.knowledge.store import sources

    org = worker_source_org(unique_org("wsh-end-to-end"))
    row = _refreshed(org)
    _owner_writes(ch_client, org)
    # The first pass copies every resource; a day's interval then leaves nothing due.
    asyncio.run(_connected(lambda: _passes(org, 2)))
    assert channel.reads() == sorted(RESOURCES) and channel.watches == 2
    channel.calls.clear()

    channel.texts["doc:two"] = _NEW_TEXT
    channel.changed = ("doc:two",)

    async def noticed() -> tuple[str, set[str]]:
        await _pass(org)
        mirror = await mirrors.live_mirror(org, TEAM)
        found = await sources.source_revisions(org, mirror, source_id_tag(row.source_id))
        return mirror, {copy["source_uri"] for copy in found}

    mirror, searchable = asyncio.run(_connected(noticed))
    assert channel.calls == [("copy", "doc:two")]
    uri = _uri(row, "doc:two")
    assert searchable == {_uri(row, i) for i in RESOURCES}
    at = {"org": org, "ns": mirror, "uri": uri}
    live = ch_client.query(
        "SELECT content FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String} AND superseded_at IS NULL",
        parameters=at,
    ).result_rows
    assert [text for (text,) in live] == [_NEW_TEXT]
    # What a search reads: the new text has chunks that no supersession has taken.
    chunks = ch_client.query(
        "SELECT content FROM loom.chunks WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String} "
        "AND doc_superseded_at IS NULL",
        parameters=at,
    ).result_rows
    assert any("harbour office" in text for (text,) in chunks)
    # The turn recorded when it asked, and the administrator is answered that time.
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    shown = _entry(control_plane_url, admin, org, TEAM, "handbook")["worker"]
    assert shown["hinted_at"] == _hinted(ch_client, org) != ""
    # A pass with no notice reads nothing.
    channel.calls.clear()
    asyncio.run(_connected(lambda: _passes(org)))
    assert channel.calls == []


def test_the_hint_time_is_shown_to_the_owner_and_an_admin_only(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
) -> None:
    """Fails when list or inspect answers the time of an early refresh to a reader of the
    namespace, to a writer who is not the registration's owner or to a caller whose
    request serves no private source, or does not answer it to the owner and to an
    administrator of the namespace."""
    from server.core import request_work
    from server.knowledge.app import sources as source_ops

    base = control_plane_url
    org = worker_source_org(unique_org("wsh-shown"))
    _refreshed(org)
    _owner_writes(ch_client, org)
    channel.changed = ("doc:one",)
    asyncio.run(_connected(lambda: _passes(org)))
    hinted = _hinted(ch_client, org)
    assert hinted, "the first pass read the named resource"

    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    reader = mint_test_token(org=org, namespaces=[TEAM], roles=["viewer"], subject="rita")
    writer = mint_test_token(org=org, namespaces=[TEAM], roles=["writer"], subject="wim")
    for token, expected in ((admin, hinted), (reader, None), (writer, None)):
        inspected = _post(base, token, "knowledge.source.inspect", at)
        assert inspected.status_code == 200, inspected.text[:300]
        listed = _entry(base, token, org, TEAM, "handbook")
        assert listed["worker"]["hinted_at"] == expected
        assert inspected.json()["worker"]["hinted_at"] == expected
        # The block every reader of the namespace is shown never holds it.
        assert "hinted_at" not in listed["sync"] and "hinted_at" not in inspected.json()["sync"]
        if expected is None:
            assert hinted not in inspected.text

    # The owner's view, as the handler builds it for a caller it verified as the owner,
    # and the view of a request that declared no private source.
    async def shown(*, owner: bool, declared: bool) -> Any:
        from server.knowledge.store import sources

        viewer = SimpleNamespace(
            owner=AsyncMock(return_value=owner), admin=AsyncMock(return_value=False)
        )
        if declared:
            request_work.begin()
        held = await sources.get_source(org, TEAM, "handbook")
        state = (await sources.read_states(org, TEAM, {"handbook": held.source_id})).get("handbook")
        return (await source_ops._worker_registration(held, viewer, state)).worker

    theirs = asyncio.run(_connected(lambda: shown(owner=True, declared=True)))
    assert theirs.hinted_at == hinted
    others = asyncio.run(_connected(lambda: shown(owner=False, declared=True)))
    assert (others.hinted_at, others.status) == (None, None)
    undeclared = asyncio.run(_connected(lambda: shown(owner=True, declared=False)))
    assert (undeclared.hinted_at, undeclared.status) == (None, None)


def test_the_hint_time_survives_a_turn_without_a_notice_and_is_dropped_by_an_older_state_write(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
) -> None:
    """Fails when a later turn with no notice drops the stored time, when the row under
    the mirror misses it, when a namespace row rewritten with only the keys a build
    without the field writes is given a time again by a turn that read nothing early, or
    when the next hinted turn does not set it."""
    from server.knowledge.app import mirrors
    from server.knowledge.store import sources

    org = worker_source_org(unique_org("wsh-kept"))
    row = _refreshed(org)
    _owner_writes(ch_client, org)
    channel.changed = ("doc:one",)
    asyncio.run(_connected(lambda: _passes(org)))
    first = _hinted(ch_client, org)
    assert first

    async def quiet_pass() -> str:
        await _pass(org)
        return await mirrors.live_mirror(org, TEAM)

    mirror = asyncio.run(_connected(quiet_pass))
    assert _hinted(ch_client, org) == first
    assert stored_detail(ch_client, org, mirror, row.source_id)["hinted_at"] == first

    # The namespace's row as a build without the field writes it: its four keys alone.
    async def older_write() -> None:
        held = await sources.read_states(org, TEAM, {"handbook": row.source_id})
        kept = json.loads(held["handbook"]["detail"])
        detail = {
            k: kept[k] for k in ("requested_at", "full", "last_synced_at", "status") if k in kept
        }
        await sources.write_state(
            org, TEAM, "handbook", source_id=row.source_id, state_value="", detail=detail
        )
        await _pass(org)

    asyncio.run(_connected(older_write))
    assert _hinted(ch_client, org) == ""
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    assert _entry(control_plane_url, admin, org, TEAM, "handbook")["worker"]["hinted_at"] == ""

    channel.changed = ("doc:three",)
    channel.calls.clear()
    asyncio.run(_connected(lambda: _passes(org)))
    assert channel.calls == [("copy", "doc:three")]
    again = _hinted(ch_client, org)
    assert again and again >= first
