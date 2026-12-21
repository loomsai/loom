"""A governance table's write records each changed governed field by its effect, against
the deployment's ClickHouse: a restrictive record before the write (its insert ends before
the write's begins), a widening one after it, both for a write that does both, none for an
ordinary change, and none with no journal store. A disabled bot, a SCIM deactivation and a
first tenant quota cut each restrict, and a first quota raise widens, as a repository quota
over a default of none does; lowering the permission-lag cap of mirrored sources restricts
and raising it widens, on the deployment. The store helpers and route handlers run in this
process (`stores`), with the ClickHouse outbox as the journal's: the server under test may
run with none."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import revocation
from server.core import governance_journal, pg
from server.core.ch import query_tag, sequential_reads
from server.core.logging_config import request_id_var
from server.identity.store import grants as grants_repo
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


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


async def _records(ch: Any, change_id: str) -> list[dict[str, Any]]:
    with sequential_reads():
        return await ch.query_all(
            "SELECT kind, effect, org, namespace, filed_on, body, committed_at "
            "FROM loom.governance_outbox WHERE change_id = {rid:String} ORDER BY committed_at",
            params={"rid": change_id},
        )


def _grant(org: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": "team",
        "subject": "user:ada@example.com",
        "role": "writer",
        "status": "active",
        "pending_role": None,
        "pending_since": None,
        "granted_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
        "granted_by": "user:bo@example.com",
        "revoked_at": None,
        "version": time.time_ns(),
        **kw,
    }


async def test_a_new_grant_widens_and_its_revocation_restricts(journal: Any) -> None:
    org = unique_org("gov-grant")
    granted = _request()
    await grants_repo.insert_row(_grant(org))
    (widening,) = await _records(journal, granted)
    assert (widening["kind"], widening["effect"]) == ("namespace_grants", "widening")
    assert (widening["org"], widening["namespace"], widening["filed_on"]) == (
        org,
        "team",
        "namespace",
    )

    revoked = _request()
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await grants_repo.insert_row(_grant(org, status="revoked", revoked_at=now))
    (restrictive,) = await _records(journal, revoked)
    assert restrictive["effect"] == "restrictive"
    assert '"revoked_at"' in restrictive["body"] and '"status"' in restrictive["body"]


async def test_a_restrictive_record_lands_before_its_write(journal: Any) -> None:
    """In `system.query_log`, a revocation's outbox insert ended before its grant insert
    began."""
    if pg.enabled():
        pytest.skip("the grant is written to its Postgres head, not to ClickHouse")
    org = unique_org("gov-order")
    _request()
    await grants_repo.insert_row(_grant(org))
    tag = f"it.governance_order {uuid.uuid4().hex}"
    _request()
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    with query_tag(tag):
        await grants_repo.insert_row(_grant(org, status="revoked", revoked_at=now))
    await journal.execute("SYSTEM FLUSH LOGS query_log")
    rows = await journal.query_all(
        "SELECT tables, query_start_time_microseconds AS began, "
        "event_time_microseconds AS ended FROM system.query_log "
        "WHERE type = 'QueryFinish' AND query_kind = 'Insert' "
        "AND startsWith(log_comment, {tag:String})",
        params={"tag": tag},
    )
    inserts = {table: r for r in rows for table in r["tables"]}
    assert inserts["loom.governance_outbox"]["ended"] <= inserts["loom.namespace_grants"]["began"]


async def test_an_everyone_viewer_grant_widens(journal: Any) -> None:
    org = unique_org("gov-everyone")
    rid = _request()
    await grants_repo.insert_row(_grant(org, subject="everyone", role="viewer"))
    (widening,) = await _records(journal, rid)
    assert widening["effect"] == "widening" and '"viewer"' in widening["body"]


async def test_a_large_group_change_is_paged_into_records_the_outbox_takes(journal: Any) -> None:
    """600 members out and 600 in: every record lands, and the pages name every member."""
    from server.identity.app import scim_groups

    org = unique_org("gov-group")
    gone = [f"user:person{i:04d}@example.com" for i in range(600)]
    came = [f"user:joiner{i:04d}@example.com" for i in range(600)]

    def row(members: list[str]) -> dict[str, Any]:
        return scim_groups.group_row(
            org, "g-1", display_name="Group", external_id="", members=members
        )

    _request()
    await scim_groups._write(row(gone), event="scim.group.create", actor="scim")
    rid = _request()
    await scim_groups._write(row(came), event="scim.group.update", actor="scim")
    records = await _records(journal, rid)
    for effect, side, members in (("restrictive", "removed", gone), ("widening", "added", came)):
        pages = [json.loads(r["body"]) for r in records if r["effect"] == effect]
        assert len(pages) > 1
        listed = [m for page in pages for e in page["rows"] for m in e["fields"]["members"][side]]
        assert sorted(listed) == members


async def test_a_collection_moved_under_a_parent_fewer_reach_restricts(journal: Any) -> None:
    """`docs` moves from `wide`, which two people reach, to `narrow`, which one reaches:
    one restrictive record naming both parents, as `collection.move` writes it."""
    from server.identity.app import collections as collections_app
    from server.identity.store import collections as collections_repo

    org = unique_org("gov-move")
    _request()
    for namespace, subject in (
        ("wide", "user:ada@example.com"),
        ("wide", "user:bo@example.com"),
        ("narrow", "user:ada@example.com"),
    ):
        await grants_repo.insert_row(_grant(org, namespace=namespace, subject=subject))
    for namespace, parent in (("wide", ""), ("narrow", ""), ("docs", "wide")):
        await collections_repo.write(
            collections_repo.collection_row(
                org, namespace, parent=parent, owner="user:ada@example.com"
            )
        )
    current = await collections_repo.fetch(org, "docs")
    assert current is not None
    row = collections_repo.collection_row(
        org,
        "docs",
        parent="narrow",
        owner=current["owner"],
        created_at=current["created_at"],
        after=current["version"],
    )
    rid = _request()
    await collections_repo.write(row, moved=await collections_app._moved(org, current, row))
    (record,) = await _records(journal, rid)
    assert (record["kind"], record["effect"], record["namespace"]) == (
        "collections",
        "restrictive",
        "docs",
    )
    (entry,) = json.loads(record["body"])["rows"]
    assert entry["fields"] == {"parent": {"old_parent": "wide", "new_parent": "narrow"}}


async def test_an_ordinary_change_writes_no_record(journal: Any) -> None:
    org = unique_org("gov-ordinary")
    _request()
    await grants_repo.insert_row(_grant(org))
    again = _request()
    await grants_repo.insert_row(_grant(org, granted_by="user:cy@example.com"))
    assert await _records(journal, again) == []


async def test_a_revocation_restricts_on_the_deployment(journal: Any) -> None:
    org = unique_org("gov-revoke")
    rid = _request()
    await revocation.revoke(f"sa:{org}", reason="credential retired", revoked_by="ops")
    (record,) = await _records(journal, rid)
    assert (record["kind"], record["effect"], record["filed_on"]) == (
        "revoked_tokens",
        "restrictive",
        "deployment",
    )
    assert record["org"] == ""


async def test_a_disabled_bot_restricts_in_its_org(journal: Any) -> None:
    from server.auth import machines
    from server.identity.app import account_admin

    org = unique_org("gov-bot")
    bot: machines.Machine = {
        "name": f"gov{uuid.uuid4().hex[:8]}",
        "org": org,
        "ns_roles": [("team", "writer")],
        "public_keys": "",
        "issuer": "https://issuer.example.com",
        "audience": "loom",
        "claims": {"tenant_id": "t1"},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1000,
        "max_access_token_s": machines.TOKEN_TTL,
        "platform_admin": False,
    }
    _request()
    await machines.save(bot, by="admin:ops", active=True)
    rid = _request()
    assert await account_admin.disable_bot(bot["name"], by="admin:ops")
    # The disable also cuts off the bot's tokens, which records its own restriction.
    (record,) = [r for r in await _records(journal, rid) if r["kind"] == "machine_identities"]
    assert (record["effect"], record["org"], record["filed_on"]) == ("restrictive", org, "org")
    (entry,) = json.loads(record["body"])["rows"]
    assert entry["fields"] == {"active": {"new": False}}


@pytest.mark.parametrize(("limit", "effect"), [(40, "widening"), (5, "restrictive")])
async def test_a_first_tenant_quota_compares_with_the_default(
    journal: Any, monkeypatch: pytest.MonkeyPatch, limit: int, effect: str
) -> None:
    """With no override stored, `tenant_quota.set` compares with the deployment default."""
    from server.insights.app.admin_models import TenantQuotaSetInput
    from server.insights.app.admin_routes import admin_tenant_quota_set
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_max_repos", 20)
    org = unique_org("gov-quota")
    rid = _request()
    await admin_tenant_quota_set(TenantQuotaSetInput(org=org, unit="code_repos", limit=limit))
    (record,) = await _records(journal, rid)
    assert (record["kind"], record["effect"], record["org"], record["filed_on"]) == (
        "runtime_overrides",
        effect,
        org,
        "org",
    )
    (entry,) = json.loads(record["body"])["rows"]
    assert entry["fields"] == {"value": {"old": 20, "new": limit}}


async def test_a_repository_quota_over_no_room_widens_and_its_clear_restricts(
    journal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a repository default of 0 an org may index none: a quota of 5 widens it, and
    clearing the quota restricts it to none again."""
    from server.insights.app.admin_models import TenantQuotaSetInput
    from server.insights.app.admin_routes import admin_tenant_quota_set
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_max_repos", 0)
    org = unique_org("gov-repos")
    seen = []
    for body in ({"limit": 5}, {"clear": True}):
        rid = _request()
        await admin_tenant_quota_set(TenantQuotaSetInput(org=org, unit="code_repos", **body))
        (record,) = await _records(journal, rid)
        (entry,) = json.loads(record["body"])["rows"]
        seen.append((record["effect"], entry["fields"]))
    assert seen == [
        ("widening", {"value": {"old": 0, "new": 5}}),
        ("restrictive", {"value": {"old": 5, "new": 0}}),
    ]


async def test_the_permission_lag_cap_restricts_when_lowered_and_widens_when_raised(
    journal: Any,
) -> None:
    """Through the change `/v1/admin/settings.set` makes, each step against the value in
    force before it; the override is cleared after, which raises the cap to its default.
    The values, both below the cap in force, stay above every bound the suite's sources
    use."""
    from server.insights.app import settings_changes
    from server.settings import settings

    name = "knowledge_source_permission_lag_max_seconds"
    before = getattr(settings, name)
    lowered, raised = before // 4, before // 2
    seen = []
    try:
        for value in (lowered, raised):
            rid = _request()
            await settings_changes.change(name, value, actor="admin:ops")
            (record,) = await _records(journal, rid)
            (entry,) = json.loads(record["body"])["rows"]
            seen.append((record["effect"], record["filed_on"], record["org"], entry["fields"]))
    finally:
        rid = _request()
        await settings_changes.change(name, clear=True, actor="admin:ops")
    (cleared,) = await _records(journal, rid)
    assert seen == [
        ("restrictive", "deployment", "", {"value": {"old": before, "new": lowered}}),
        ("widening", "deployment", "", {"value": {"old": lowered, "new": raised}}),
    ]
    assert cleared["effect"] == "widening"


async def test_a_scim_deactivation_restricts(journal: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A PATCH that sets `active` false, as its handler makes it (`scim.update`)."""
    from server.auth import account_lifecycle, scim
    from server.knowledge.app.connected_accounts import stop_subjects

    async def no_wait(cutoff: datetime) -> None:
        return None

    monkeypatch.setattr(revocation, "wait_out", no_wait)
    # A direct call needs the downstream cleanup the HTTP root binds.
    monkeypatch.setattr(account_lifecycle, "_stopper", stop_subjects)
    email = f"gov-{uuid.uuid4().hex[:8]}@example.com"
    _request()
    user = await scim.create(email, email, active=True, emails=[])
    try:
        rid = _request()
        await scim.update(user["id"], active=False)
        (record,) = [r for r in await _records(journal, rid) if r["kind"] == "scim_users"]
        assert record["effect"] == "restrictive"
        (entry,) = json.loads(record["body"])["rows"]
        assert entry["fields"] == {"active": {"new": False}}
    finally:  # a SCIM user names no org, so the run's purge leaves it
        with governance_journal.ungoverned("the test's own SCIM user removed"):
            if pg.enabled():
                await pg.execute("DELETE FROM loom.scim_users WHERE id = $1", user["id"])
            else:
                await journal.execute(
                    "ALTER TABLE loom.scim_users DELETE WHERE id = {id:String} "
                    "SETTINGS mutations_sync = 2",
                    params={"id": user["id"]},
                )


async def test_no_journal_store_writes_no_record(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: None)
    org = unique_org("gov-none")
    async with stores() as ch:
        rid = _request()
        await grants_repo.insert_row(_grant(org))
        assert await _records(ch, rid) == []


async def test_a_write_outside_governed_write_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    governance_journal._BYPASS.clear()
    org = unique_org("gov-bypass")
    async with stores() as ch:
        await ch.insert("loom.namespace_grants", [_grant(org)])
    sites = governance_journal.bypasses()
    governance_journal._BYPASS.clear()
    assert [(s["kind"], s["table"]) for s in sites] == [("bypass", "loom.namespace_grants")]
    assert sites[0]["site"]  # the first server frame, else the query tag, else "?"
