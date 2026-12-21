"""Repository groups on a real server and a real ClickHouse: the three ops over HTTP, the
store's statements, an edit's whole path in-process (the claim, the version, the fresh
reads and the deduplicated insert), and the reads that take `repo_group`.

A token of another org is refused alike whether or not the org holds the group, and finds
no group of that name to read in its own org. An edit naming namespaces the org has not
indexed is refused with their names, and an edit's audit row reaches no reader of a
single member. Two namespaces registered in `loom.code_repos` of a fresh org stand in for
indexed repositories: in-process at once, and on the server once it reads the registry
again.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.code.api.models_repo_groups import (
    CodeRepoGroupDeleteInput,
    CodeRepoGroupListInput,
    CodeRepoGroupSetInput,
)
from server.code.app import repo_groups
from server.code.app.index import repo_registry as reg
from server.code.domain.repo_groups import GroupRecord
from server.code.store import repo_groups as store
from server.core.datetimes import naive_utc_now
from server.core.errors import NotFoundError, PreconditionFailedError
from server.core.repo_base import _default_client
from server.observability.audit import digest
from server.settings import settings
from tests.integration._resources import unique_org

MEMBERS = ("code-orders", "code-billing")


def _post(base: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=body)


def _sign_in_enforced(base: str) -> bool:
    return httpx.get(f"{base}/v1/me/service_accounts", timeout=10.0).status_code == 401


def test_an_edit_naming_namespaces_the_org_has_not_indexed_is_refused(
    control_plane_url: str,
) -> None:
    if _sign_in_enforced(control_plane_url):
        pytest.skip("drives the ops as the auth-off caller, who is admin on every namespace")
    org = unique_org("groups-unknown")
    body = {"org": org, "repo_group": "checkout", "members": ["code-x", "code-y"]}
    r = _post(control_plane_url, "code.repo_group.set", body)
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["message"] == (
        f"code.repo_group.set: not indexed code namespaces of org {org!r}: code-x, code-y"
    )
    r = _post(control_plane_url, "code.repo_group.delete", {"org": org, "repo_group": "checkout"})
    assert r.status_code == 404, r.text[:300]
    assert r.json()["detail"]["message"] == "code.repo_group.delete: no repository group 'checkout'"
    r = _post(control_plane_url, "code.repo_group.list", {"org": org})
    assert r.status_code == 200 and r.json() == {"groups": []}


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    client = _default_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    name = unique_org("groups")
    try:
        yield name
    finally:
        for table in ("code_repos", "code_repo_groups"):
            await client.execute(
                f"DELETE FROM loom.{table} WHERE org = {{org:String}}", params={"org": name}
            )
        reg.set_registry_repos([], frozenset())
        await client.disconnect()


async def _register(org: str, *namespaces: str) -> None:
    for ns in namespaces:
        await reg.insert_entry(
            org=org,
            namespace=ns,
            repo=f"it/{ns}",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by="member",
        )
    assert await reg.read_registry()


def _rec(org: str, version: int, **over: Any) -> GroupRecord:
    # Microseconds ending in 999, so a read that rounded instead of truncating shows.
    now = naive_utc_now().replace(microsecond=678_999)
    fields: dict[str, Any] = {
        "org": org,
        "repo_group": "checkout",
        "members": ("code-b", "code-a"),
        "description": "pay",
        "created_at": now,
        "updated_at": now,
        "is_deleted": False,
        "version": version,
    }
    return GroupRecord(**(fields | over))


def _ms(at: datetime) -> datetime:
    return at.replace(microsecond=at.microsecond // 1_000 * 1_000)


def _as_read(rec: GroupRecord) -> GroupRecord:
    """`rec` as a read answers it: `DateTime64(3)` keeps milliseconds, and the client
    answers naive UTC, as the handlers write it."""
    return dataclasses.replace(rec, created_at=_ms(rec.created_at), updated_at=_ms(rec.updated_at))


async def test_the_store_keeps_the_newest_version_and_lands_a_retry_once(org: str) -> None:
    client = _default_client()
    first = _rec(org, 10)
    await store.write_group(first, base_version=0)
    # The same base version again, as a write whose claim ran out would retry it: dropped.
    await store.write_group(_rec(org, 11, members=("code-c", "code-d")), base_version=0)
    assert await store.fetch_group(org, "checkout") == _as_read(first)
    rows = await client.query_all(
        "SELECT count() AS n FROM loom.code_repo_groups WHERE org = {org:String}", {"org": org}
    )
    assert int(rows[0]["n"]) == 1
    tomb = _rec(org, 12, is_deleted=True, description="")
    await store.write_group(tomb, base_version=10)
    assert await store.fetch_group(org, "checkout") == _as_read(tomb)
    assert await store.groups_of_org(org, fresh=True) == []
    other = _rec(org, 13, repo_group="back-office", members=("code-c", "code-d"))
    again = _rec(org, 14, created_at=datetime(2026, 1, 2, 3, 4, 5, 6_999))
    await store.write_group(other, base_version=0)
    await store.write_group(again, base_version=12)
    live = await store.groups_of_org(org, fresh=True)
    assert live == [_as_read(other), _as_read(again)]


async def test_an_edit_round_trip_on_clickhouse(org: str) -> None:
    await _register(org, *MEMBERS, "code-ledger")
    before = _ms(naive_utc_now())
    created = await repo_groups.handle_code_repo_group_set(
        CodeRepoGroupSetInput(
            org=org, repo_group="checkout", members=list(MEMBERS), description="pay", if_version=0
        )
    )
    assert created.created and created.group.members == list(MEMBERS)
    stored = await store.fetch_group(org, "checkout")
    assert stored is not None
    assert stored == GroupRecord(
        org=org,
        repo_group="checkout",
        members=MEMBERS,
        description="pay",
        created_at=stored.created_at,
        updated_at=stored.created_at,
        is_deleted=False,
        version=created.group.version,
    )
    # Naive UTC: a time zone applied on the way in or out would move it by hours.
    assert before <= stored.created_at <= naive_utc_now()
    listed = await repo_groups.handle_code_repo_group_list(CodeRepoGroupListInput(org=org))
    (group,) = listed.groups
    assert group.readable and group.maintainer and group.version == created.group.version
    # The answer stamps the millisecond the table keeps, so it equals the row read back.
    assert group.updated_at == created.group.updated_at

    # Two edits from the version read: the claim lets one land, the other reads its row.
    v = created.group.version
    results = await asyncio.gather(
        repo_groups.handle_code_repo_group_set(
            CodeRepoGroupSetInput(
                org=org, repo_group="checkout", members=[*MEMBERS, "code-ledger"], if_version=v
            )
        ),
        repo_groups.handle_code_repo_group_set(
            CodeRepoGroupSetInput(
                org=org, repo_group="checkout", members=["code-ledger", MEMBERS[0]], if_version=v
            )
        ),
        return_exceptions=True,
    )
    landed = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, PreconditionFailedError)]
    assert len(landed) == 1 and len(refused) == 1, results
    assert refused[0].extra["current_version"] == landed[0].group.version > v
    # The replace keeps the first write's created_at, read from the table and written back.
    after = await store.fetch_group(org, "checkout")
    assert after is not None and stored.updated_at <= after.updated_at
    assert after == dataclasses.replace(
        stored,
        members=tuple(landed[0].group.members),
        description="",
        updated_at=after.updated_at,
        version=landed[0].group.version,
    )

    gone = await repo_groups.handle_code_repo_group_delete(
        CodeRepoGroupDeleteInput(org=org, repo_group="checkout")
    )
    assert gone.members == landed[0].group.members
    assert (
        await repo_groups.handle_code_repo_group_list(CodeRepoGroupListInput(org=org))
    ).groups == []
    with pytest.raises(NotFoundError):
        await repo_groups.handle_code_repo_group_delete(
            CodeRepoGroupDeleteInput(org=org, repo_group="checkout")
        )
    again = await repo_groups.handle_code_repo_group_set(
        CodeRepoGroupSetInput(org=org, repo_group="checkout", members=list(MEMBERS), if_version=0)
    )
    assert again.created and again.group.version > landed[0].group.version


async def test_another_orgs_token_is_refused_alike_whatever_the_org_holds(
    org: str, control_plane_url: str, mint_test_token
) -> None:
    await _register(org, *MEMBERS)
    await repo_groups.handle_code_repo_group_set(
        CodeRepoGroupSetInput(org=org, repo_group="checkout", members=list(MEMBERS))
    )
    other = unique_org("groups-other")
    token = mint_test_token(org=other, namespaces=["*"], roles=["admin"])
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0, headers=headers) as c:
        held = await c.post(
            "/v1/code.repo_group.delete", json={"org": org, "repo_group": "checkout"}
        )
        never = await c.post("/v1/code.repo_group.delete", json={"org": org, "repo_group": "never"})
        listed = await c.post("/v1/code.repo_group.list", json={"org": org})
        # The token's own org, named: a code op naming no org acts in LOOM_CODE_ORG.
        own = await c.post("/v1/code.repo_group.list", json={"org": other})
    assert held.status_code == never.status_code == listed.status_code == 403, held.text[:300]
    assert held.json() == never.json() == listed.json()
    another = f"token is for another org: the token's org is '{other}'"
    assert held.json()["detail"]["message"] == another
    assert own.status_code == 200 and own.json() == {"groups": []}
    kept = await store.fetch_group(org, "checkout")
    assert kept is not None and not kept.is_deleted


def test_a_read_naming_a_group_keeps_its_mode_rules(control_plane_url: str) -> None:
    if _sign_in_enforced(control_plane_url):
        pytest.skip("drives the ops as the auth-off caller, who is admin on every namespace")
    org = unique_org("groups-modes")
    named = {"org": org, "repo_group": "checkout"}
    grep = _post(control_plane_url, "code.grep", {**named, "pattern": "orders"})
    assert grep.status_code == 422, grep.text[:300]
    assert grep.json()["detail"]["message"] == (
        "code.grep: repo_group works in mode 'presence' (which repositories contain the "
        "pattern); for lines, call code.grep with namespace set to one member"
    )
    symbol = _post(control_plane_url, "code.symbol", {**named, "name": "Order"})
    assert symbol.status_code == 422, symbol.text[:300]
    assert symbol.json()["detail"]["message"] == (
        "code.symbol: repo_group works with presence: true (which repositories define "
        "it); for the definition, call code.symbol with namespace set to one member"
    )
    both = _post(
        control_plane_url, "code.search", {**named, "query": "orders", "namespaces": list(MEMBERS)}
    )
    assert both.status_code == 422, both.text[:300]
    assert both.json()["detail"]["message"] == (
        "code.search: repo_group and namespaces are exclusive; pass one"
    )
    missing = _post(control_plane_url, "code.search", {**named, "query": "orders"})
    assert missing.status_code == 404, missing.text[:300]
    assert missing.json()["detail"]["message"] == "code.search: no repository group 'checkout'"


async def test_another_orgs_token_finds_no_group_to_read(
    org: str, control_plane_url: str, mint_test_token
) -> None:
    await _register(org, *MEMBERS)
    await repo_groups.handle_code_repo_group_set(
        CodeRepoGroupSetInput(org=org, repo_group="checkout", members=list(MEMBERS))
    )
    other = unique_org("groups-other")
    token = mint_test_token(org=other, namespaces=["*"], roles=["admin"])
    headers = {"Authorization": f"Bearer {token}"}
    # The token's own org, named: a code op naming no org acts in LOOM_CODE_ORG.
    body = {"org": other, "query": "orders", "repo_group": "checkout"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0, headers=headers) as c:
        held = await c.post("/v1/code.search", json=body)
        never = await c.post("/v1/code.search", json={**body, "repo_group": "never"})
        named = await c.post("/v1/code.search", json={**body, "org": org})
    assert held.status_code == never.status_code == 404, held.text[:300]
    assert held.json()["detail"]["message"] == "code.search: no repository group 'checkout'"
    assert never.json()["detail"]["message"] == "code.search: no repository group 'never'"
    assert named.status_code == 403, named.text[:300]
    another = f"token is for another org: the token's org is '{other}'"
    assert named.json()["detail"]["message"] == another


@pytest.mark.slow
async def test_a_group_read_runs_on_every_member_over_http(
    org: str, control_plane_url: str
) -> None:
    if _sign_in_enforced(control_plane_url):
        pytest.skip("drives the ops as the auth-off caller, who is admin on every namespace")
    await _register(org, *MEMBERS, "code-ledger")
    await repo_groups.handle_code_repo_group_set(
        CodeRepoGroupSetInput(org=org, repo_group="checkout", members=list(MEMBERS))
    )
    body = {"org": org, "query": "orders", "repo_group": "checkout"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as c:
        # The server reads new registry rows within code_repos_refresh_seconds (30 s) and
        # the org's groups within 30 s; until then the group has no member it can read.
        deadline = time.monotonic() + 75
        while (r := await c.post("/v1/code.search", json=body)).status_code == 404:
            assert time.monotonic() < deadline, r.text[:300]
            await asyncio.sleep(1)
        assert r.status_code == 200, r.text[:300]
        fanout = r.json()["fanout"]
        assert (fanout["repo_group"], fanout["namespaces"]) == ("checkout", list(MEMBERS))
        presence = await c.post(
            "/v1/code.grep",
            json={
                "org": org,
                "pattern": "orders",
                "mode": "presence",
                "repo_group": "checkout",
                "namespace": MEMBERS[1],
            },
        )
        assert presence.status_code == 200, presence.text[:300]
        rows = presence.json()["presence"]
        assert [row["namespace"] for row in rows] == [MEMBERS[1], MEMBERS[0]]
        outside = await c.post("/v1/code.search", json={**body, "namespace": "code-ledger"})
    assert outside.status_code == 422, outside.text[:300]
    assert outside.json()["detail"]["message"] == (
        "code.search: namespace 'code-ledger' is not an indexed member of repository group "
        "'checkout'; pass one of its members as namespace"
    )


@pytest.mark.slow
async def test_a_token_scoped_to_the_members_reads_the_group_naming_one(
    org: str, control_plane_url: str
) -> None:
    # The transport checks a scoped token on `namespace` before the handler reads the
    # group (with none named, on the deployment's default code namespace, or 400
    # IDENTITY_INCOMPLETE when there is none), so the read names a member.
    await _register(org, *MEMBERS)
    await repo_groups.handle_code_repo_group_set(
        CodeRepoGroupSetInput(org=org, repo_group="checkout", members=list(MEMBERS))
    )
    token = mint_token(
        subject="test-suite",
        org=org,
        namespaces=list(MEMBERS),
        roles=["viewer"],
        ns_roles=dict.fromkeys(MEMBERS, "viewer"),
        ttl_seconds=600,
    )
    body = {"org": org, "namespace": MEMBERS[1], "query": "orders", "repo_group": "checkout"}
    async with httpx.AsyncClient(
        base_url=control_plane_url, timeout=30.0, headers={"Authorization": f"Bearer {token}"}
    ) as c:
        # Within 30 s each the server reads the new registry rows and the org's groups.
        deadline = time.monotonic() + 75
        while (r := await c.post("/v1/code.search", json=body)).status_code == 404:
            assert time.monotonic() < deadline, r.text[:300]
            await asyncio.sleep(1)
        assert r.status_code == 200, r.text[:300]
        fanout = r.json()["fanout"]
        assert (fanout["repo_group"], fanout["namespaces"]) == (
            "checkout",
            [MEMBERS[1], MEMBERS[0]],
        )
        presence = await c.post(
            "/v1/code.symbol",
            json={
                "org": org,
                "namespace": MEMBERS[0],
                "name": "Order",
                "presence": True,
                "repo_group": "checkout",
            },
        )
    assert presence.status_code == 200, presence.text[:300]
    assert [row["namespace"] for row in presence.json()["presence"]] == list(MEMBERS)


async def _audit_subjects(org: str, op: str) -> list[dict[str, Any]]:
    """The subjects of `op`'s audit rows in `org`, oldest first, once one is written."""
    client = _default_client()
    deadline = time.monotonic() + 10
    while True:
        rows = await client.query_all(
            "SELECT namespace, subject FROM loom.audit_log "
            "WHERE org = {org:String} AND event_type = {op:String} ORDER BY ts",
            {"org": org, "op": op},
        )
        if rows or time.monotonic() > deadline:
            # Filed under no member: only a caller that reads the org whole reads it.
            assert {r["namespace"] for r in rows} == {"-"}, rows
            return [json.loads(r["subject"]) for r in rows]
        await asyncio.sleep(0.2)


async def _group_rows(base: str, token: str, org: str) -> list[dict[str, Any]]:
    """The group edit rows `audit.list` answers the holder of `token` in `org`."""
    async with httpx.AsyncClient(
        base_url=base, timeout=30.0, headers={"Authorization": f"Bearer {token}"}
    ) as c:
        r = await c.post("/v1/audit.list", json={"org": org, "limit": 100})
    assert r.status_code == 200, r.text[:300]
    return [row for row in r.json()["rows"] if row["event_type"].startswith("code.repo_group.")]


@pytest.mark.slow
async def test_an_edit_round_trip_over_http_is_audited(
    org: str, control_plane_url: str, mint_test_token
) -> None:
    if _sign_in_enforced(control_plane_url):
        pytest.skip("drives the ops as the auth-off caller, who is admin on every namespace")
    await _register(org, *MEMBERS)
    body = {
        "org": org,
        "repo_group": "checkout",
        "members": list(MEMBERS),
        "description": "pay",
        "if_version": 0,
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as c:
        # The server reads new registry rows within code_repos_refresh_seconds (30 s);
        # until then it answers 422, naming the members it does not index yet.
        deadline = time.monotonic() + 45
        while (r := await c.post("/v1/code.repo_group.set", json=body)).status_code == 422:
            assert time.monotonic() < deadline, r.text[:300]
            await asyncio.sleep(1)
        assert r.status_code == 200, r.text[:300]
        created = r.json()
        assert created["created"] and created["added"] == list(MEMBERS)
        version = created["group"]["version"]
        # With no filter, and with one. The transport fills an absent `namespace` with
        # the deployment's code namespace when one is set; neither list reads it.
        for query in ({"org": org}, {"org": org, "member": MEMBERS[1]}):
            listed = await c.post("/v1/code.repo_group.list", json=query)
            (group,) = listed.json()["groups"]
            assert (group["members"], group["version"], group["maintainer"]) == (
                list(MEMBERS),
                version,
                True,
            )
        gone = await c.post(
            "/v1/code.repo_group.delete", json={"org": org, "repo_group": "checkout"}
        )
        assert gone.status_code == 200 and gone.json()["members"] == list(MEMBERS)
    assert await _audit_subjects(org, "code.repo_group.set") == [
        {
            "org": org,
            "repo_group": "checkout",
            "members": sorted(MEMBERS),
            "added": list(MEMBERS),
            "removed": [],
            "created": True,
            "deleted": False,
            "version": version,
            "description": digest("pay"),
        }
    ]
    (deleted,) = await _audit_subjects(org, "code.repo_group.delete")
    assert deleted["deleted"] and deleted["members"] == sorted(MEMBERS)
    assert "description" not in deleted
    # A reader of the smallest member alone reads neither row, so no name of the other.
    viewer = mint_test_token(org=org, namespaces=[min(MEMBERS)], roles=["viewer"])
    assert await _group_rows(control_plane_url, viewer, org) == []
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"])
    rows = await _group_rows(control_plane_url, admin, org)
    assert sorted(row["event_type"] for row in rows) == [
        "code.repo_group.delete",
        "code.repo_group.set",
    ]
    # The org admin lists both members, so it reads each row as stored.
    for row in rows:
        subject = json.loads(row["subject"])
        assert subject["members"] == sorted(MEMBERS) and "hidden_members" not in subject
