"""The cap on a mirrored source's permission bound, against a running server and its
ClickHouse: an assignment, or its preview, whose bound is above the cap is refused naming
the cap's setting and value, and stores no source; a platform admin's raise of the cap
writes one widening governance record and its clear one restrictive record; a namespace
admin's attempt is refused 403.

The journal case runs the settings change in this process with the ClickHouse outbox as
the journal's, as `test_governance_routes.py` does: the server under test may run with no
journal store. Its raise is cleared in the same case and only widens while it holds, so no
other case reads a narrower cap; the refused bound is above every cap but the largest."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core import governance_journal, settings_overrides
from server.core.ch import sequential_reads
from server.core.logging_config import request_id_var
from tests.integration._in_process import stores
from tests.integration._resources import auth_on_sync, seed_namespaces, unique_org
from tests.integration.test_source_worker_turn_ch import DIGEST, HOME, WORKER, _post

CAP = "knowledge_source_permission_lag_max_seconds"
BOUND_MAX_S = 604_800  # the largest bound and cap there is


def _assignment(org: str, **fields: Any) -> dict[str, Any]:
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
        "items": [{"id": "page-1"}],
        **fields,
    }


def test_a_bound_above_the_cap_is_refused_naming_the_setting(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mirrored assignment or its preview takes a bound above the cap, or the
    refusal does not name the setting and the cap in force, or a source is stored."""
    org = worker_source_org(unique_org("bound-cap"))
    seed_namespaces(ch_client, [{"org": org, "namespace": HOME, "owner_email": WORKER}])
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="host-control")
    body = _assignment(org, access="mirrored", permission_lag_bound_s=BOUND_MAX_S)
    for op in ("knowledge.source.worker_assign_preview", "knowledge.source.worker_assign"):
        refused = _post(control_plane_url, host, op, body)
        assert refused.status_code == 422, refused.text[:300]
        detail = refused.json()["detail"]
        assert (detail["code"], detail["reason"], detail["setting"]) == (
            "BAD_CONFIG",
            "bound_above_cap",
            CAP,
        )
        assert 60 <= detail["limit"] < BOUND_MAX_S
        assert detail["message"].startswith(
            f"permission_lag_bound_s is at most {detail['limit']} s on this deployment"
        )
    listed = _post(
        control_plane_url, host, "knowledge.source.list", {"org": org, "namespace": HOME}
    )
    assert listed.status_code == 200, listed.text[:300]
    assert listed.json()["sources"] == []


@pytest.fixture
async def journal(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """A request of its own, recorded to ClickHouse's outbox."""
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    async with stores() as ch:
        yield ch


def _request() -> str:
    rid = uuid.uuid4().hex
    request_id_var.set(rid)
    return rid


async def _record(ch: Any, change_id: str) -> tuple[str, str, dict[str, Any]]:
    """The one record the change wrote: its effect, where it is filed and its fields."""
    with sequential_reads():
        (row,) = await ch.query_all(
            "SELECT kind, effect, filed_on, body FROM loom.governance_outbox "
            "WHERE change_id = {rid:String}",
            params={"rid": change_id},
        )
    assert row["kind"] == "runtime_overrides"
    (entry,) = json.loads(row["body"])["rows"]
    return row["effect"], row["filed_on"], entry["fields"]


async def test_a_platform_admins_raise_of_the_cap_is_journalled_as_a_widening(
    journal: Any,
) -> None:
    """Fails when a raise of the cap writes no widening record filed on the deployment, or
    its clear no restrictive one; the change is the one `/v1/admin/settings.set` makes
    once its platform-admin gate passed."""
    from server.insights.app import settings_changes

    held = int(settings_overrides.started_with(CAP))
    raised = held + 3600
    assert raised <= BOUND_MAX_S
    rid = _request()
    await settings_changes.change(CAP, raised, actor="admin:ops")
    try:
        assert await _record(journal, rid) == (
            "widening",
            "deployment",
            {"value": {"old": held, "new": raised}},
        )
    finally:
        rid = _request()
        await settings_changes.change(CAP, clear=True, actor="admin:ops")
    assert await _record(journal, rid) == (
        "restrictive",
        "deployment",
        {"value": {"old": raised, "new": held}},
    )


def test_a_namespace_admin_cannot_raise_the_cap(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when anyone but a platform admin changes the cap. Only a server that requires
    sign-in gates its admin routes, so the case runs in CI's auth-on step."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("a server without sign-in opens its admin routes to every caller")
    org = unique_org("bound-cap-admin")
    for roles in (["admin"], ["org_admin"]):
        token = mint_test_token(
            org=org,
            namespaces=["*"],
            roles=roles,
            subject="ana@example.com",
            is_service_account=False,
        )
        refused = httpx.post(
            f"{control_plane_url}/v1/admin/settings.set",
            json={"name": CAP, "value": BOUND_MAX_S},
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        assert refused.status_code == 403, (roles, refused.text[:300])
