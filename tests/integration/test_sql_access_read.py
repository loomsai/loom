"""`insights.sql_access` on a live server: the SQL users `loom sql-access`
granted a namespace are listed with their views and how the grant covers it; a
caller who does not administer the namespace sees no name; a revoked user and a
restricted namespace list nothing. Grants are made in-process on the test's
stores and the op is called through the server. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.cli.sql_access import _login_check
from server.core import pg
from server.core.ch import get_client
from server.insights.app import sql_access
from server.insights.domain import sql_surface as surface
from server.insights.domain.sql_surface import Scope
from tests.integration._resources import (
    ch_client_from_env,
    grant_rows,
    past_rate_limit,
    seed_namespaces,
    unique_org,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.lite_differs(
        "SQL access runs as separate ClickHouse users, which chDB does not have"
    ),
]

OP = "insights.sql_access"
NS = "alice-home"


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


def _name(label: str) -> str:
    return f"it_sqlr_{label}_{uuid.uuid4().hex[:8]}"


async def _store_scope(raw: Any, rows: list[list[Any]]) -> None:
    """Scope rows `[user, org, namespace, granted]` written where the server reads them, as
    a grant the command would refuse: the Postgres table under its authority, else
    `loom.sql_access` in ClickHouse through `raw`."""
    if not pg.enabled():
        raw.insert("loom.sql_access", rows, column_names=surface.ACCESS_COLUMNS[:4])
        return
    users, orgs, namespaces, granted = (list(c) for c in zip(*rows, strict=True))
    await pg.execute(
        "INSERT INTO loom.sql_access (user_name, org, namespace, granted) "
        "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::boolean[]) "
        "ON CONFLICT (org, namespace, user_name) DO UPDATE SET granted = EXCLUDED.granted",
        users,
        orgs,
        namespaces,
        granted,
    )


async def _granted(ch: Any, user: str, scope: Scope, *views: str) -> None:
    await sql_access.grant(user, scope, login_check=_login_check, views=views or None, ch=ch)


async def _ask(
    base: str, token: str, org: str, namespace: str = NS, *, own: tuple[str, ...] = ()
) -> httpx.Response:
    """The op's answer, asked again while it lists a grant of the whole
    deployment that is not one of `own`: a test beside this one holds such a
    grant for a moment, and it covers every namespace. Each ask carries its
    own request id."""
    body = {"org": org, "namespace": namespace}
    async with httpx.AsyncClient(base_url=base, timeout=60.0) as c:
        for _ in range(60):
            headers = {
                "Authorization": f"Bearer {token}",
                "X-Request-Id": f"sqlr-{uuid.uuid4().hex}",
            }
            r = await past_rate_limit(lambda h=headers: c.post(f"/v1/{OP}", json=body, headers=h))
            if r.status_code != 200 or all(
                g["scope"] != "deployment" or g["user"] in own for g in r.json()["grants"]
            ):
                break
            await asyncio.sleep(0.5)
        return r


async def _answer(
    base: str, token: str, org: str, namespace: str = NS, *, own: tuple[str, ...] = ()
) -> dict[str, Any]:
    r = await _ask(base, token, org, namespace, own=own)
    assert r.status_code == 200, r.text[:300]
    return r.json()


async def test_an_administrator_lists_one_grant_with_its_user_and_views(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    org, user = unique_org("sqlr-admin"), _name("lead")
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin"], subject="alice")
    before = datetime.now(UTC)
    try:
        await _granted(ch, user, Scope(org, (NS,)), "runs")
        answer = await _answer(control_plane_url, admin, org)
        (entry,) = answer["grants"]
        assert (entry["user"], entry["views"], entry["scope"]) == (user, ["runs"], "namespace")
        changed = datetime.fromisoformat(entry["updated_at"])
        assert changed.tzinfo is not None and abs((changed - before).total_seconds()) < 600
        assert answer["statement"] == (
            "1 SQL user is granted this namespace and reads it through runs."
        )
        flags = ("truncated", "views_unread", "restricted", "restricted_in_configuration_only")
        assert answer["total"] == 1 and not any(answer[flag] for flag in flags)
        # A namespace of the org no scope row covers.
        other = mint_test_token(org=org, namespaces=["bob-home"], roles=["admin"], subject="bob")
        none = await _answer(control_plane_url, other, org, "bob-home")
        assert (none["grants"], none["total"]) == ([], 0)
        assert none["statement"] == "No SQL user is granted this namespace."
    finally:
        await sql_access.revoke(user, ch=ch)


async def test_a_member_sees_the_grant_its_views_and_no_name(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    org, user = unique_org("sqlr-member"), _name("lead")
    try:
        await _granted(ch, user, Scope(org, (NS,)), "memories", "runs")
        for role in ("viewer", "writer"):
            member = mint_test_token(org=org, namespaces=[NS], roles=[role], subject="carol")
            r = await _ask(control_plane_url, member, org)
            assert r.status_code == 200, r.text[:300]
            assert user not in r.text
            (entry,) = r.json()["grants"]
            assert entry["user"] is None
            assert (entry["views"], entry["scope"]) == (["memories", "runs"], "namespace")
            assert r.json()["statement"].endswith("through memories, runs.")
    finally:
        await sql_access.revoke(user, ch=ch)


async def test_the_list_is_empty_after_a_revoke(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    org, user = unique_org("sqlr-revoke"), _name("lead")
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin"], subject="alice")
    try:
        await _granted(ch, user, Scope(org, (NS,)), "runs")
        assert [g["user"] for g in (await _answer(control_plane_url, admin, org))["grants"]] == [
            user
        ]
    finally:
        await sql_access.revoke(user, ch=ch)
    after = await _answer(control_plane_url, admin, org)
    assert (after["grants"], after["total"]) == ([], 0)
    assert after["statement"] == "No SQL user is granted this namespace."


async def test_an_organisation_wide_grant_has_scope_organization_and_all_has_scope_deployment(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("sqlr-scope")
    named, wide, everything = _name("named"), _name("wide"), _name("all")
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin"], subject="alice")
    try:
        await _granted(ch, named, Scope(org, (NS, "team")), "runs")
        await _granted(ch, wide, Scope(org, ("*",)), "runs")
        await _granted(ch, everything, Scope(surface.ALL, ()), "usage_daily")
        answer = await _answer(control_plane_url, admin, org, own=(everything,))
        scopes = {g["user"]: (g["scope"], g["views"]) for g in answer["grants"]}
        assert {user: scopes.get(user) for user in (named, wide, everything)} == {
            named: ("namespace", ["runs"]),
            wide: ("organization", ["runs"]),
            everything: ("deployment", ["usage_daily"]),
        }
        # By user name, and the views of all of them in the surface's order.
        assert [g["user"] for g in answer["grants"]] == sorted(scopes)
        assert answer["statement"].endswith("read it through usage_daily, runs.")
    finally:
        for user in (named, wide, everything):
            await sql_access.revoke(user, ch=ch)


async def test_a_restricted_namespace_answers_no_grants(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    org, user = unique_org("sqlr-restricted"), _name("lead")
    raw = ch_client_from_env()
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    # The directory row before any request names the org. The command refuses a
    # scope that names a restricted namespace, so the row is written as one a
    # grant made before the classification left behind.
    columns = ["org", "namespace", "owner_email", "description", "tags", "active", "kind"]
    columns += ["visibility", "classification", "created_at", "updated_at"]
    values = [org, NS, "alice", "restricted", [], True, "memory", "private", "restricted"]
    seed_namespaces(raw, [dict(zip(columns, [*values, now, now], strict=True))])
    grant = {
        "org": org,
        "namespace": NS,
        "subject": "alice",
        "role": "admin",
        "granted_at": now,
        "granted_by": "alice",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }
    await grant_rows(ch, [grant])
    await _store_scope(raw, [[user, org, NS, True]])
    try:
        admin = mint_test_token(org=org, namespaces=[NS], roles=["admin"], subject="alice")
        r = await _ask(control_plane_url, admin, org)
        assert r.status_code == 200, r.text[:300]
        answer = r.json()
        assert answer["restricted"] is True and (answer["grants"], answer["total"]) == ([], 0)
        assert user not in r.text
        assert answer["statement"] == (
            "This namespace is restricted: the SQL views leave it out, so no SQL user reads it."
        )
    finally:
        await _store_scope(raw, [[user, org, NS, False]])
        raw.close()


async def test_a_narrowed_token_is_refused(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    org, user = unique_org("sqlr-narrow"), _name("lead")
    try:
        await _granted(ch, user, Scope(org, (NS,)), "runs")
        for scope in ("own_user", "own_session"):
            narrowed = mint_test_token(
                org=org,
                namespaces=[NS],
                roles=["admin"],
                subject="alice",
                read_scope=scope,
                read_user_id="alice",
                session_id="s1",
            )
            r = await _ask(control_plane_url, narrowed, org)
            assert r.status_code == 403, r.text[:300]
            assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
            assert user not in r.text and "runs" not in r.text
    finally:
        await sql_access.revoke(user, ch=ch)


async def test_five_hundred_sql_users_are_listed_in_two_statements(
    ch: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    """520 users whose rows cover the namespace among 5,000 rows of other
    namespaces: one scope read and one grants read list them, the scope read
    returns one user more than the answer lists, and the answer stops at 500.
    Under the Postgres authority the scope read is Postgres's, and ClickHouse
    logs the grants read alone."""
    org, tag = unique_org("sqlr-many"), uuid.uuid4().hex[:8]
    cap = surface.LISTED_USERS
    real = [f"it_sqlr_{tag}_{n:04d}" for n in range(10)]
    raw = ch_client_from_env()
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin"], subject="alice")
    covering = [[f"it_sqlr_{tag}_{n:04d}", org, NS, True] for n in range(cap + 20)]
    elsewhere = [[f"it_sqlr_{tag}_{n:04d}", org, f"other-{n}", True] for n in range(5000)]
    try:
        # Ten of the users exist and hold the runs view; the rest are rows only.
        for user in real:
            await _granted(ch, user, Scope(org, (NS,)), "runs")
        await _store_scope(raw, covering[len(real) :] + elsewhere)
        r = await _ask(control_plane_url, admin, org)
        request_id = r.request.headers["X-Request-Id"]
        assert r.status_code == 200, r.text[:300]
        answer = r.json()
        assert answer["truncated"] is True and answer["total"] == cap == len(answer["grants"])
        assert [g["user"] for g in answer["grants"]] == [row[0] for row in covering[:cap]]
        assert [g["views"] for g in answer["grants"]] == [["runs"]] * 10 + [[]] * (cap - 10)
        assert "other-" not in r.text
        assert answer["statement"] == (
            "500 SQL users are granted this namespace and read it through runs. "
            "The list stops at 500 SQL users; more are granted."
        )

        raw.command("SYSTEM FLUSH LOGS query_log")
        logged = raw.query(
            "SELECT if(has(tables, 'system.grants'), 'grants', 'scope') AS read, result_rows "
            "FROM system.query_log WHERE event_time > now() - INTERVAL 30 MINUTE "
            "AND type = 'QueryFinish' AND position(log_comment, {rid:String}) > 0 "
            "AND hasAny(tables, ['system.grants', 'loom.sql_access'])",
            parameters={"rid": request_id},
        ).result_rows
        if pg.enabled():
            assert [str(read) for read, _ in logged] == ["grants"], logged
        else:
            # One read of the scope rows and one of the grants, however many users are
            # listed.
            assert sorted(str(read) for read, _ in logged) == ["grants", "scope"], logged
            (returned,) = [int(rows) for read, rows in logged if read == "scope"]
            # The scope read hands the server one user more than it lists, not all 520 and
            # none of the 5,000 other rows. Its read_rows is no bound: under FINAL
            # ClickHouse counts a row once for each stream that reads its granule where two
            # parts' keys overlap.
            assert returned == cap + 1, logged
    finally:
        for user in real:
            await sql_access.revoke(user, ch=ch)
        gone = [[row[0], row[1], row[2], False] for row in covering[len(real) :] + elsewhere]
        await _store_scope(raw, gone)
        raw.close()
