"""A source assigned to a worker subject whose turns arrive less often than a copy bound,
against ClickHouse and the server: the gap a turn's commit keeps, the flag the source list
and the inspection answer from it, and the warning a change of a bound answers with the
sources named.

A change of a bound through the route is adopted by every process of the server within
`overrides_adopted`, and each case removes its override when it ends. The cases lower
only the withhold bound and raise the delete bound: nothing is deleted by either.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from unittest import mock

import httpx
import pytest

from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import unique_org
from tests.integration.test_assigned_source_ch import _row
from tests.integration.test_knowledge_source_expiry import (
    _assign,
    _host,
    _imported,
    _left,
    connected,  # noqa: F401 — the fixture of an adviser run in the test process
)
from tests.integration.test_knowledge_source_expiry import _listed as _source_list
from tests.integration.test_source_worker_turn_ch import HOME, _assigned, _claimed, _post

WITHHOLD = "knowledge_source_worker_copy_withhold_seconds"
DELETE = "knowledge_source_worker_copy_max_age_seconds"
FULL = "knowledge_source_sync_full_interval_seconds"
HOUR = 3600
DAY = 86_400
FRESH = timedelta(minutes=5)


def _admin(base: str) -> httpx.AsyncClient:
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return httpx.AsyncClient(base_url=base, headers=headers, timeout=30)


@contextlib.asynccontextmanager
async def _changed(base: str, name: str, value: int) -> AsyncIterator[dict[str, Any]]:
    """The route's answer to a change of setting `name` to `value`, once every process
    of the server has adopted it. The override is removed when the block ends."""
    async with _admin(base) as admin:
        made = await admin.post("/v1/admin/settings.set", json={"name": name, "value": value})
        assert made.status_code == 200, made.text[:300]
        try:
            await overrides_adopted()
            yield dict(made.json())
        finally:
            cleared = await admin.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert cleared.status_code == 200, cleared.text[:300]
            await overrides_adopted()


def _viewer(mint_test_token: Any, org: str, namespace: str = HOME) -> str:
    return str(mint_test_token(org=org, namespaces=[namespace], roles=["viewer"], subject="vera"))


def _syncs(base: str, token: str, org: str) -> dict[str, dict[str, Any]]:
    """The sync block of each source of the org's home, by name."""
    return {s["name"]: dict(s["sync"]) for s in _source_list(base, token, org)["sources"]}


def _inspected(base: str, token: str, org: str, name: str = "notes") -> dict[str, Any]:
    body = {"org": org, "namespace": HOME, "name": name}
    answer = _post(base, token, "knowledge.source.inspect", body)
    assert answer.status_code == 200, answer.text[:300]
    return dict(answer.json()["sync"])


def _with_gap(at: tuple[Any, ...], label: str, gap: int) -> tuple[str, str]:
    """An org whose source `notes` was verified five minutes ago and holds a stored gap
    of `gap` seconds: the org and a viewer's token."""
    base, mint_test_token, ch_client, worker_source_org = at
    org, _worker = _assigned(base, mint_test_token, ch_client, worker_source_org, label)
    _left(ch_client, org, "notes", "ok", FRESH, verified_gap_s=gap)
    return org, _viewer(mint_test_token, org)


def _named(answer: dict[str, Any], org: str) -> list[dict[str, Any]]:
    """The sources of `org` the warnings of a settings change name."""
    return [s for w in answer["warnings"] for s in w["sources"] if s["org"] == org]


@contextlib.contextmanager
def _only(org: str) -> Iterator[None]:
    """The adviser's read as it answers with `org` alone in the store: the registry is
    shared with every other test's sources."""
    from server.knowledge.store import sources as store

    read = store.sources_with_gap_above

    async def own(bound: int, *, limit: int, ch: Any = None) -> tuple[int, list[Any]]:
        _found, rows = await read(bound, limit=100_000, ch=ch)
        mine = [row for row in rows if row.org == org]
        return len(mine), mine[:limit]

    with mock.patch.object(store, "sources_with_gap_above", own):
        yield


# ---- the gap a commit keeps and the flag the list answers ----


@pytest.mark.asyncio
async def test_a_source_whose_turns_are_two_hours_apart_is_flagged_under_a_bound_of_one_hour(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the commit of a second verified turn does not keep the seconds since
    the first, or the list and the inspection do not flag the source `withhold` once the
    live withhold bound is under that gap."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "gap-kept")
    viewer = _viewer(mint_test_token, org)
    _imported(base, worker, org, {"notes"})
    assert "verified_gap_s" not in _state(ch_client, org)
    _left(ch_client, org, "notes", "ok", timedelta(seconds=2 * HOUR))
    turn = _claimed(base, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    ended = {**mine, "seq": 1, "done": True, "listing": "complete"}
    assert _post(base, worker, "knowledge.source.worker.commit", ended).status_code == 200
    assert abs(_state(ch_client, org)["verified_gap_s"] - 2 * HOUR) <= 60

    before = _syncs(base, viewer, org)["notes"]
    assert abs(before["verified_gap_seconds"] - 2 * HOUR) <= 60 and before["outside_bound"] == ""
    async with _changed(base, WITHHOLD, HOUR):
        listed = _syncs(base, viewer, org)["notes"]
        inspected = _inspected(base, viewer, org)
    for sync in (listed, inspected):
        assert abs(sync["verified_gap_seconds"] - 2 * HOUR) <= 60, sync
        assert sync["outside_bound"] == "withhold", sync


def _state(ch_client: Any, org: str, name: str = "notes") -> dict[str, Any]:
    ((detail,),) = ch_client.query(
        "SELECT detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        parameters={"org": org, "ns": HOME, "key": f"knowledge_source:{name}"},
    ).result_rows
    return dict(json.loads(detail))


def test_a_gap_above_the_delete_bound_is_flagged_delete(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source whose verified turns are 30 days apart is not flagged `delete`
    at the default bounds, on the list or on the inspection."""
    at = (control_plane_url, mint_test_token, ch_client, worker_source_org)
    org, viewer = _with_gap(at, "gap-delete", 30 * DAY)
    listed = _syncs(control_plane_url, viewer, org)["notes"]
    assert (listed["verified_gap_seconds"], listed["outside_bound"]) == (30 * DAY, "delete")
    assert _inspected(control_plane_url, viewer, org)["outside_bound"] == "delete"


@pytest.mark.asyncio
async def test_a_source_with_one_turn_is_judged_by_its_schedule(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source with one verified turn answers another gap than the interval
    its schedule gives (the full interval for a container listed whole, the sync
    interval for named documents), or is not flagged once a bound is under it."""
    from server.settings import settings

    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "gap-schedule")
    whole = {"selection": "listed", "changed_since": False, "items": [{"id": "space-1"}]}
    _assign(base, _host(mint_test_token, org), org, "wiki", **whole)
    _imported(base, worker, org, {"notes", "wiki"})
    viewer = _viewer(mint_test_token, org)
    full = int(settings.knowledge_source_sync_full_interval_seconds)
    often = int(settings.knowledge_source_sync_interval_seconds)

    shown = _syncs(base, viewer, org)
    assert (shown["wiki"]["verified_gap_seconds"], shown["wiki"]["outside_bound"]) == (full, "")
    assert (shown["notes"]["verified_gap_seconds"], shown["notes"]["outside_bound"]) == (often, "")
    assert HOUR < full and often <= HOUR
    async with _changed(base, WITHHOLD, HOUR):
        shown = _syncs(base, viewer, org)
    assert shown["wiki"]["outside_bound"] == "withhold"
    assert shown["notes"]["outside_bound"] == ""


def test_a_bound_above_the_gap_flags_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source whose turns are two hours apart is flagged at the default
    bounds, which are both above that."""
    at = (control_plane_url, mint_test_token, ch_client, worker_source_org)
    org, viewer = _with_gap(at, "gap-inside", 2 * HOUR)
    listed = _syncs(control_plane_url, viewer, org)["notes"]
    assert (listed["verified_gap_seconds"], listed["outside_bound"]) == (2 * HOUR, "")


def test_a_reader_of_another_namespace_sees_neither_field(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a reader of another namespace of the org is answered the flagged
    source, by its own namespace's list or by the list or the inspection of the
    source's namespace."""
    base = control_plane_url
    at = (base, mint_test_token, ch_client, worker_source_org)
    org, viewer = _with_gap(at, "gap-other", 30 * DAY)
    other = _viewer(mint_test_token, org, "elsewhere")
    assert _source_list(base, other, org, "elsewhere")["sources"] == []
    for op, more in (
        ("knowledge.source.list", {}),
        ("knowledge.source.inspect", {"name": "notes"}),
    ):
        refused = _post(base, other, op, {"org": org, "namespace": HOME, **more})
        assert refused.status_code in (403, 404), refused.text[:300]
        assert "outside_bound" not in refused.text and "verified_gap" not in refused.text
    # The sentinel: the namespace's own reader is shown the flag.
    assert _syncs(base, viewer, org)["notes"]["outside_bound"] == "delete"


# ---- the warning a change of a bound answers ----


@pytest.mark.asyncio
async def test_a_bound_of_an_hour_names_a_source_whose_turns_are_two_hours_apart(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when lowering the withhold bound under a source's stored gap answers no
    warning, names another source or another gap, or leaves the list without its flag."""
    base = control_plane_url
    org, viewer = _with_gap((base, mint_test_token, ch_client, worker_source_org), "warned", 7200)
    async with _changed(base, WITHHOLD, HOUR) as answer:
        flagged = _syncs(base, viewer, org)["notes"]["outside_bound"]
    (warning,) = answer["warnings"]
    assert (warning["code"], warning["setting"]) == ("bound_shorter_than_turns", WITHHOLD)
    assert _named(answer, org) == [
        {"org": org, "namespace": HOME, "name": "notes", "gap_seconds": 7200}
    ]
    assert flagged == "withhold"


@pytest.mark.asyncio
async def test_a_bound_above_every_gap_warns_nothing(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when a bound above every stored gap warns, or a gap equal to the bound is
    named. The sentinel: a bound under the gap names the source through the same read."""
    from server.knowledge.app import copy_bounds

    at = (control_plane_url, mint_test_token, ch_client, worker_source_org)
    org, _viewer_token = _with_gap(at, "warned-none", 7200)
    was = {"value": 129600, "source": "default"}
    with _only(org):
        above = await copy_bounds.advise(WITHHOLD, before=was, after={"value": 4 * HOUR})
        equal = await copy_bounds.advise(WITHHOLD, before=was, after={"value": 7200})
        (under,) = await copy_bounds.advise(WITHHOLD, before=was, after={"value": HOUR})
    assert above == [] and equal == []
    assert under["sources"] == [
        {"org": org, "namespace": HOME, "name": "notes", "gap_seconds": 7200}
    ]
    assert under["more"] == 0


@pytest.mark.asyncio
async def test_the_delete_bound_names_a_source_and_says_it_is_deleted(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a change of the delete bound that leaves a source's gap above it does
    not name the source under the delete bound's setting. The bound is raised: nothing
    is deleted by the change."""
    base = control_plane_url
    at = (base, mint_test_token, ch_client, worker_source_org)
    org, viewer = _with_gap(at, "warned-delete", 30 * DAY)
    async with _changed(base, DELETE, 14 * DAY) as answer:
        flagged = _syncs(base, viewer, org)["notes"]["outside_bound"]
    (warning,) = answer["warnings"]
    assert (warning["code"], warning["setting"]) == ("bound_shorter_than_turns", DELETE)
    assert _named(answer, org) == [
        {"org": org, "namespace": HOME, "name": "notes", "gap_seconds": 30 * DAY}
    ]
    assert flagged == "delete"


@pytest.mark.asyncio
async def test_a_source_without_a_stored_gap_is_not_named(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source with one verified turn, which holds no stored gap, is named
    by the warning of a bound under its schedule, or the list does not flag it."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "warned-first")
    whole = {"selection": "listed", "changed_since": False, "items": [{"id": "space-1"}]}
    _assign(base, _host(mint_test_token, org), org, "wiki", **whole)
    _imported(base, worker, org, {"notes", "wiki"})
    async with _changed(base, WITHHOLD, HOUR) as answer:
        flagged = _syncs(base, _viewer(mint_test_token, org), org)["wiki"]["outside_bound"]
    assert _named(answer, org) == []
    assert flagged == "withhold"


@pytest.mark.asyncio
async def test_the_value_is_stored_whatever_the_warning(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a change that answers a warning is not the value in force, is not
    listed as an override, or leaves no audit row."""
    base = control_plane_url
    org, _viewer_token = _with_gap(
        (base, mint_test_token, ch_client, worker_source_org), "warned-stored", 7200
    )
    value = HOUR + 7
    async with _changed(base, WITHHOLD, value) as answer, _admin(base) as admin:
        assert _named(answer, org) != []
        listed = await admin.post("/v1/admin/settings.list", json={"prefix": WITHHOLD})
        assert listed.status_code == 200, listed.text[:300]
        (row,) = listed.json()["settings"]
        assert (row["value"], row["source"]) == (value, "override")

        async def recorded() -> dict[str, Any] | None:
            r = await admin.post("/v1/admin/settings.history", json={"name": WITHHOLD, "limit": 20})
            assert r.status_code == 200, r.text[:300]
            mine = [c for c in r.json()["changes"] if c["value"] == value and not c["cleared"]]
            return mine[0] if mine else None

        change = await eventually(recorded, max_wait=30, description="the change's audit row")
    assert change["previous"] == answer["warnings"][0]["previous"]
    assert change["previous_source"] == answer["warnings"][0]["previous_source"]


@pytest.mark.asyncio
async def test_the_warning_carries_the_previous_value(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a warning's `previous` and `previous_source` are not the setting's row
    before the change (a default the first time, the override the second), or a reset
    that puts the bound back above the source's gap still names the source."""
    base = control_plane_url
    org, _viewer_token = _with_gap(
        (base, mint_test_token, ch_client, worker_source_org), "warned-previous", 7200
    )
    async with _admin(base) as admin:
        listed = await admin.post("/v1/admin/settings.list", json={"prefix": WITHHOLD})
        (before,) = listed.json()["settings"]
        assert before["source"] != "override" and before["value"] > 7200
    async with _changed(base, WITHHOLD, HOUR) as first, _admin(base) as admin:
        again = await admin.post("/v1/admin/settings.set", json={"name": WITHHOLD, "value": 5400})
        assert again.status_code == 200, again.text[:300]
        reset = await admin.post("/v1/admin/settings.set", json={"name": WITHHOLD, "clear": True})
        assert reset.status_code == 200, reset.text[:300]
        # The override the block removes when it ends.
        kept = await admin.post("/v1/admin/settings.set", json={"name": WITHHOLD, "value": 5400})
        assert kept.status_code == 200, kept.text[:300]
    (warning,) = first["warnings"]
    assert (warning["previous"], warning["previous_source"]) == (before["value"], before["source"])
    (warning,) = again.json()["warnings"]
    assert (warning["previous"], warning["previous_source"]) == (HOUR, "override")
    assert _named(again.json(), org) != []
    assert _named(reset.json(), org) == []


@pytest.mark.asyncio
async def test_the_route_is_refused_to_a_namespace_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the settings route, whose warning names sources of every org, is
    served without the platform administrator's gate, or that gate admits a namespace's
    administrator; a refused caller changes nothing. The gate is called as the router
    calls it, with auth required and the token verified."""
    from fastapi import HTTPException
    from starlette.requests import Request

    from server.auth import bearer
    from server.auth.jwt import AuthInfo
    from server.insights.app import admin_routes, settings_changes
    from server.operations.base import Role
    from server.settings import settings

    paths = {getattr(route, "path", "") for route in admin_routes.admin_router.routes}
    assert "/v1/admin/settings.set" in paths
    assert [d.dependency for d in admin_routes.admin_router.dependencies] == [
        admin_routes.require_admin
    ]
    changed = mock.AsyncMock()
    monkeypatch.setattr(settings_changes, "change", changed)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    request = Request({"type": "http", "method": "POST", "headers": []})

    async def gate(roles: tuple[Any, ...], **claims: Any) -> Any:
        principal = {"subject": "nadia", "org": "acme", "namespaces": (HOME,), "roles": roles}
        info = AuthInfo(**principal, is_service_account=False, **claims)

        async def verified(header: Any) -> Any:
            return info

        monkeypatch.setattr(bearer, "verify_bearer_header", verified)
        return await admin_routes.require_admin(request)

    for roles, claims in (
        ((Role.ADMIN,), {}),
        ((Role.ORG_ADMIN,), {}),
        ((Role.PLATFORM_ADMIN,), {"ns_roles": {HOME: Role.ADMIN}}),
    ):
        with pytest.raises(HTTPException) as refused:
            await gate(roles, **claims)
        assert refused.value.status_code == 403
    changed.assert_not_awaited()
    # The sentinel: the platform administrator on an unscoped token passes.
    assert (await gate((Role.PLATFORM_ADMIN,))).subject == "nadia"


@pytest.mark.asyncio
async def test_a_failing_adviser_stores_the_value_and_says_advice_is_unavailable(
    connected: Any,  # noqa: F811
) -> None:
    """Fails when a store that does not answer the adviser's read fails the change,
    leaves the value unstored or unaudited, or answers anything but
    `advice_unavailable`."""
    from server.core import settings_overrides
    from server.insights.app import settings_changes
    from server.knowledge.store import sources as store

    actor = f"test:{uuid.uuid4().hex[:12]}"
    value = int(settings_overrides.row(WITHHOLD)["value"]) + 60

    async def down(*_: Any, **__: Any) -> Any:
        raise ConnectionError("the state store does not answer")

    try:
        with mock.patch.object(store, "sources_with_gap_above", down):
            row, warnings = await settings_changes.change(WITHHOLD, value, actor=actor)
        assert warnings == [{"code": "advice_unavailable", "setting": WITHHOLD}]
        assert row is not None and (row["value"], row["source"]) == (value, "override")
        await settings_overrides.refresh()
        assert settings_overrides.row(WITHHOLD)["value"] == value

        async def audited() -> list[dict[str, Any]]:
            changes = await settings_changes.history(WITHHOLD, 20)
            return [c for c in changes if c["actor"] == actor]

        (change,) = await eventually(audited, max_wait=30, description="the change's audit row")
        assert (change["value"], change["cleared"]) == (value, False)
    finally:
        await settings_changes.change(WITHHOLD, clear=True, actor=actor)
        await overrides_adopted()


# ---- the read at the size of a large deployment ----

SOURCES = 5_000
OUTSIDE = 30
# Above any gap another test's source holds, so the count is this test's alone.
FAR = 10**9


async def _registry_rows(org: str) -> tuple[list[dict[str, Any]], list[list[str]]]:
    """SOURCES active assigned sources of `org`, one in each of SOURCES namespaces, as
    the store writes a registry row, and a state row for each: OUTSIDE of them with a
    gap above FAR, the others with a gap of an hour."""
    from server.knowledge.store import sources as store

    written: list[dict[str, Any]] = []

    class Kept:
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            written.extend(rows)

    await store.insert_assigned_source(_row(org), ch=Kept())  # type: ignore[arg-type]
    (one,) = written
    registry, states = [], []
    for n in range(SOURCES):
        namespace = f"team-{n:04}"
        registry.append({**one, "namespace": namespace, "source_id": str(uuid.UUID(int=n + 1))})
        gap = FAR + n + 1 if n % 100 == 0 and n < OUTSIDE * 100 else HOUR
        detail = {"status": "ok", "verified_gap_s": gap}
        states.append([org, namespace, "knowledge_source:notes", "", json.dumps(detail)])
    return registry, states


@pytest.mark.slow
@pytest.mark.asyncio
async def test_a_change_on_five_thousand_sources_answers_in_four_seconds(
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when the adviser over 5,000 assigned sources in 5,000 namespaces takes more
    than four seconds or more than one statement, reads a state row that is no assigned
    source's, names more than 20 sources, or loses the count of the others."""
    from server.knowledge.app import copy_bounds

    org = worker_source_org(unique_org("warned-many"))
    registry, states = await _registry_rows(org)
    names = list(registry[0])
    ch_client.insert(
        "loom.knowledge_sources", [[row[c] for c in names] for row in registry], column_names=names
    )
    # A state row of no source, with a gap above the bound: it is never counted.
    stray = [
        org,
        "team-none",
        "knowledge_source:notes",
        "",
        json.dumps({"verified_gap_s": 2 * FAR}),
    ]
    ch_client.insert(
        "loom.code_index_state",
        [*states, stray],
        column_names=["org", "namespace", "state_key", "state_value", "detail"],
    )
    await connected.execute("SYSTEM FLUSH LOGS query_log")
    began_at = (await connected.query_one("SELECT toString(now64(6)) AS at"))["at"]
    began = time.monotonic()
    (warning,) = await copy_bounds.advise(
        WITHHOLD, before={"value": 129600, "source": "default"}, after={"value": FAR}
    )
    took = time.monotonic() - began
    assert took < 4.0, took
    assert warning["code"] == "bound_shorter_than_turns"
    assert len(warning["sources"]) == 20 and warning["more"] == OUTSIDE - 20
    assert {s["org"] for s in warning["sources"]} == {org}
    assert [s["namespace"] for s in warning["sources"]] == sorted(
        s["namespace"] for s in warning["sources"]
    )
    assert all(s["gap_seconds"] > FAR for s in warning["sources"])

    await connected.execute("SYSTEM FLUSH LOGS query_log")
    logged = await connected.query_all(
        "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' "
        "AND event_date >= yesterday() "
        "AND event_time_microseconds >= toDateTime64({began:String}, 6) "
        "AND startsWith(log_comment, 'settings.copy_bounds') "
        "AND query_kind = 'Select' AND has(tables, 'loom.code_index_state')",
        params={"began": began_at},
    )
    assert len(logged) == 1, logged
