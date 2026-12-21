"""An org's own SCIM token against a real Postgres (LOOM_PG_DSN) and ClickHouse
(LOOM_CH_HOST), each test in a Postgres database of its own (server/auth/org_scim_tokens.py,
the org_scim_tokens migration): a token issued, taken on its org's host alone and refused
once revoked; an org's users kept apart from another org's and from the cell's; a
deactivation by an org's token revoking the subject in that org alone; an org's deletion
leaving none of its tokens and users; the person check of a SCIM-enforced cell reading the
cell's users and the org's own, the org's active users admitting only while the org holds a
live token; on a cell that does not require provisioning, an email an org deactivated kept
out of that org alone; and the reads of both scopes on the primary key."""

from __future__ import annotations

import contextlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import (
    account_lifecycle,
    authz,
    org_host,
    org_scim_tokens,
    pg_scim,
    pg_service_accounts,
    revocation,
    scim,
    service_accounts,
    sso_links,
)
from server.cli import instance_export
from server.core import cell, mode_steps, pg
from server.core.ch import query_tag
from server.core.datetimes import as_aware_utc
from server.erasure.store import org_scope
from server.identity.app import invites
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import register_rows, unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


@pytest.fixture
async def admin(monkeypatch: pytest.MonkeyPatch, ch: Any) -> AsyncIterator[Any]:
    """The server's pool on a migrated database of the test's own and a connection to it,
    the users copied, with SCIM's connected-account stop recorded instead of run, and this
    process's revocation snapshot and token index put back afterwards."""
    import asyncpg

    for name, empty in (
        ("_revoked_jtis", frozenset()),
        ("_revoked_folded", frozenset()),
        ("_revoked_before", {}),
        ("_cut_off", {}),
        ("_recent", []),
        ("_loaded", False),
        ("_loaded_at", 0.0),
    ):
        monkeypatch.setattr(revocation, name, empty)

    @contextlib.asynccontextmanager
    async def unserialized(subject: str) -> AsyncIterator[None]:
        yield

    async def no_wait(cutoff: datetime) -> None:
        return None

    async def stopped(subjects: list[str], **_: Any) -> None:
        return None

    monkeypatch.setattr(revocation, "subject_change", unserialized)
    monkeypatch.setattr(revocation, "wait_out", no_wait)
    monkeypatch.setattr(account_lifecycle, "_stopper", stopped)
    monkeypatch.setattr(settings, "scim_token", "s" * 40)
    authz._ENDED.clear()
    org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)
    async with own_database(locale="C") as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        conn = await asyncpg.connect(dsn)
        try:
            await _boot(ch, service_accounts.STEP)
            await _boot(ch, scim.STEP)
            await _boot(ch, sso_links.STEP)
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()
            authz._ENDED.clear()
            org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)


async def _boot(ch: Any, step: str) -> int:
    from server import boot
    from server.erasure.domain.scopes import Unfinished

    with query_tag(f"boot.{step}"):
        return await mode_steps.run_once(step, boot.MODE_STEPS[step](ch, Unfinished()))


async def _account(ch: Any, org: str, owner: str, email: str) -> None:
    """An SSO account of `owner` in `org` whose contact is `email`, as JIT makes one."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await register_rows(
        ch,
        [
            {
                "org": org,
                "namespace": f"ns-{uuid.uuid4().hex[:8]}",
                "owner_email": owner,
                "contact_email": email,
                "password_hash": "",
                "description": "",
                "tags": [],
                "active": True,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
        ],
    )


def _service_account(org: str, maker: str) -> dict[str, Any]:
    """A live token `maker` made in `org` yesterday."""
    made = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=1)
    name = f"ci-{uuid.uuid4().hex[:6]}"
    return {
        "org": org,
        "name": name,
        "sa_subject": f"sa:{name}",
        "namespaces": ["docs"],
        "roles": ["writer"],
        "ttl_days": 0,
        "created_by": maker,
        "created_at": made,
        "expires_at": None,
        "revoked_at": None,
        "revoked_by": "",
        "kind": "service_account",
        "client": "",
        "inherit_creator_grants": True,
        "ns_roles": "{}",
        "lineage": [maker],
        "saves_to": "",
    }


async def _create(email: str, org: str = "", **kw: Any) -> dict[str, Any]:
    entry = [{"value": email, "type": "work", "primary": True}]
    return await scim.create(email, email, active=kw.pop("active", True), emails=entry, org=org)


async def _on_host(org: str, presented: str) -> str | None:
    bound = org_host.bind(org)
    try:
        return await org_scim_tokens.org_of(presented)
    finally:
        org_host.unbind(bound)


async def test_a_token_is_taken_on_its_orgs_host_alone_and_refused_once_revoked(
    admin: Any,
) -> None:
    acme, beta = unique_org("oscim-a"), unique_org("oscim-b")
    token, token_id = await org_scim_tokens.issue(acme)
    stored = await admin.fetch("SELECT * FROM loom.org_scim_tokens")
    assert [(r["org"], r["token_hash"], r["revoked_at"]) for r in stored] == [
        (acme, token_id, None)
    ]
    assert token not in json.dumps([dict(r) for r in stored], default=str)
    assert await _on_host(acme, token) == acme
    assert await _on_host(beta, token) is None
    assert await _on_host("", token) is None
    assert await org_scim_tokens.holding_orgs() == frozenset({acme})

    assert await org_scim_tokens.revoke(beta, token_id) == 0
    assert await org_scim_tokens.revoke(acme, token_id) == 1
    assert await _on_host(acme, token) is None
    assert await org_scim_tokens.holding_orgs() == frozenset()
    (row,) = await admin.fetch("SELECT revoked_at FROM loom.org_scim_tokens")
    assert row["revoked_at"] is not None  # kept, as a revoked grant is


async def test_an_orgs_users_are_its_own(admin: Any) -> None:
    acme, beta = unique_org("oscim-a"), unique_org("oscim-b")
    email = f"ana-{uuid.uuid4().hex[:8]}@example.com"
    cell_user = await _create(email)
    acme_user = await _create(email, acme)
    beta_user = await _create(email, beta)
    assert len({cell_user["id"], acme_user["id"], beta_user["id"]}) == 3
    assert acme_user["id"] == scim.user_id(email, acme)
    stored = await admin.fetchrow(
        "SELECT org, active, deleted FROM loom.scim_users WHERE id = $1", acme_user["id"]
    )
    assert dict(stored) == {"org": acme, "active": True, "deleted": False}

    # Nothing of another org is found, read, changed or deleted through an org's scope.
    assert await scim.get(beta_user["id"], org=acme) is None
    assert (await scim.find(email, org=acme) or {})["id"] == acme_user["id"]
    total, rows = await scim.page(1, 10, org=acme)
    assert (total, [r["id"] for r in rows]) == (1, [acme_user["id"]])
    assert await scim.page(1, 10, email=email, org=acme) == (1, rows)
    assert await scim.update(beta_user["id"], active=False, org=acme) is None
    assert not await scim.delete(beta_user["id"], org=acme)
    assert not await scim.delete(cell_user["id"], org=acme)
    for org, user in (("", cell_user), (beta, beta_user)):
        assert (await scim.get(user["id"], org=org) or {}).get("active") == 1
    # The cell's scope reads the cell's users alone.
    assert (await scim.page(1, 10))[0] == 1


async def test_an_org_tokens_deactivation_revokes_the_subject_in_that_org_alone(
    admin: Any, ch: Any
) -> None:
    u = uuid.uuid4().hex[:8]
    email = f"ivan-{u}@example.com"
    acme, beta = unique_org("oscim-a"), unique_org("oscim-b")
    owners = {acme: f"ivan-a-{u}", beta: f"ivan-b-{u}"}
    for org, owner in owners.items():
        await _account(ch, org, owner, email)
    issued_at = int(time.time()) - 5
    # The person's token in each org, and one of the same name in the other org.
    tokens = {
        (org, maker): _service_account(org, maker)
        for org in (acme, beta)
        for maker in (owners[acme], owners[beta])
    }
    for row in tokens.values():
        await pg_service_accounts.upsert(row)

    made = await _create(email, acme, active=False)
    assert made["subjects"] == [owners[acme]]
    rows = await revocation.scim_revocations(list(owners.values()), org=acme)
    assert set(rows) == {owners[acme]} and rows[owners[acme]]["issued_before"] is None
    # Nothing under the cell's key, and nothing of the same person in another org.
    assert await revocation.scim_revocations(list(owners.values())) == {}
    assert revocation.is_revoked(owners[acme], issued_at=issued_at, org=acme)
    assert not revocation.is_revoked(owners[beta], issued_at=issued_at, org=beta)
    assert not revocation.is_revoked(owners[acme], issued_at=issued_at)
    assert await scim.deactivated(email, org=acme)
    assert not await scim.deactivated(email, org=beta)
    assert not await scim.deactivated(email, org="")
    # Every reader of a subject's revocations takes the org's in that org alone: a store
    # read, an invite's maker, a steward or an acted-for subject.
    for org, owner, revoked in ((acme, owners[acme], True), (beta, owners[acme], False)):
        assert await revocation.subjects_revoked([owner], issued_at=issued_at, org=org) is revoked
        assert invites._revoked(org, owner, issued_at) is revoked
        assert revocation.revoked_outright_any_case(owner.upper(), org) is revoked
    assert not await revocation.subjects_revoked([owners[acme]], issued_at=issued_at, org="")
    # The person's token in the org is revoked for good, as the cell's deactivation does; a
    # token of the same name in another org is another account's and stays.
    for (org, maker), row in tokens.items():
        stored = await pg_service_accounts.get(org, row["name"])
        assert stored is not None
        assert (stored["revoked_by"] == "scim") is ((org, maker) == (acme, owners[acme]))
    # An export names the refusals with the org they hold in, the account's and the
    # address's, each subject asked about in its own org.
    named = [(org, owner.lower()) for org, owner in owners.items()]
    named += [(org, email) for org in owners]
    assert await instance_export.revocations(ch, named) == sorted(
        [
            {"org": acme, "subject": owners[acme].lower(), "reason": scim.DEACTIVATED},
            {"org": acme, "subject": email, "reason": "deactivated by the org's SCIM"},
        ],
        key=lambda r: r["subject"],
    )

    # A reactivation narrows the revocation to the tokens issued before it.
    await scim.update(made["id"], active=True, org=acme)
    rows = await revocation.scim_revocations([owners[acme]], org=acme)
    cutoff = rows[owners[acme]]["issued_before"]
    assert cutoff is not None
    after = int(as_aware_utc(cutoff).timestamp()) + 1
    await revocation.refresh()
    assert revocation.is_revoked(owners[acme], issued_at=issued_at, org=acme)
    assert not revocation.is_revoked(owners[acme], issued_at=after, org=acme)


async def test_an_orgs_deletion_leaves_none_of_its_tokens_and_users(admin: Any) -> None:
    acme, beta = unique_org("oscim-a"), unique_org("oscim-b")
    email = f"dana-{uuid.uuid4().hex[:8]}@example.com"
    for org in (acme, beta):
        await org_scim_tokens.issue(org)
        await _create(email, org)
    await org_scim_tokens.issue(acme)
    await _create(email)
    counts = await org_scope.pg_counts(acme)
    assert (counts["pg:loom.org_scim_tokens"], counts["pg:loom.scim_users"]) == (2, 1)
    async with pg.connection() as conn, conn.transaction():
        for table in ("loom.org_scim_tokens", "loom.scim_users"):
            (batch,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == table]
            n, _, after = await org_scope.delete_pg_batch(conn, acme, batch, None, 1)
            while n:
                n, _, after = await org_scope.delete_pg_batch(conn, acme, batch, after, 1)
    counts = await org_scope.pg_counts(acme)
    assert "pg:loom.org_scim_tokens" not in counts and "pg:loom.scim_users" not in counts
    counts = await org_scope.pg_counts(beta)
    assert (counts["pg:loom.org_scim_tokens"], counts["pg:loom.scim_users"]) == (1, 1)
    assert await scim.find(email) is not None  # the cell's user is no org's


@pytest.fixture
def enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "scim_token", "lsc_first_" + "a" * 64)
    monkeypatch.setattr(cell, "mode", lambda: "enforced")
    monkeypatch.setattr(cell, "deployment_id", lambda: "it-deployment")


async def _refused(subject: str, org: str) -> bool:
    authz._ENDED.clear()  # a decision is remembered for a moment
    return await scim.refuses_subject(subject, org=org)


async def test_an_enforced_cell_admits_by_the_orgs_users_only_while_it_holds_a_token(
    admin: Any, enforced: None
) -> None:
    acme, beta = unique_org("oscim-a"), unique_org("oscim-b")
    u = uuid.uuid4().hex[:8]
    erin, frank, gina = (f"{n}-{u}@example.com" for n in ("erin", "frank", "gina"))
    # The cell provisioned erin; acme's own users are frank, and gina, whom the cell
    # provisioned too.
    await _create(erin)
    await _create(gina)
    await _create(frank, acme)
    acme_gina = await _create(gina, acme)

    # Before acme holds a token its own users admit nobody; the cell's admit as before.
    assert await _refused(frank, acme)
    assert not await _refused(erin, acme)
    token, token_id = await org_scim_tokens.issue(acme)
    assert not await _refused(frank, acme)
    assert await _refused(frank, beta)  # acme's users admit nobody in another org
    assert not await _refused(erin, acme)  # the first token refuses none the cell provisioned
    assert not await _refused(gina, acme)

    # An inactive user in either scope refuses, whatever the other says.
    await scim.update(acme_gina["id"], active=False, org=acme)
    assert await _refused(gina, acme)
    assert not await _refused(gina, beta)
    await scim.update(acme_gina["id"], active=True, org=acme)
    assert not await _refused(gina, acme)
    cell_gina = await scim.find(gina)
    assert cell_gina is not None
    await scim.update(cell_gina["id"], active=False)
    assert await _refused(gina, acme)
    assert await _refused(gina, beta)

    # Once its tokens are all revoked, acme's active users admit nobody again.
    await org_scim_tokens.revoke(acme, token_id)
    assert await _refused(frank, acme)
    assert not await _refused(erin, acme)


async def test_without_required_provisioning_an_orgs_deactivation_keeps_the_email_out_of_it(
    admin: Any,
) -> None:
    acme, beta = unique_org("oscim-a"), unique_org("oscim-b")
    email = f"hana-{uuid.uuid4().hex[:8]}@example.com"
    await _create(email, acme, active=False)  # no account of hers in acme: nothing to revoke
    assert await _refused(email, acme)  # a first sign-in's JIT into acme is refused
    assert not await _refused(email, beta)
    assert not await scim.deactivated(email, org="")


async def _statements(call: Callable[[], Awaitable[Any]]) -> list[tuple[str, tuple[Any, ...]]]:
    sent: list[tuple[str, tuple[Any, ...]]] = []
    real = pg.fetch

    async def recording(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return await real(sql, *args)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pg, "fetch", recording)
        await call()
    return sent


async def test_the_reads_of_both_scopes_use_the_primary_key(admin: Any) -> None:
    await admin.execute(
        "INSERT INTO loom.scim_users (org, id, user_name, folded, email, addresses, active, "
        "deleted, subjects) SELECT CASE WHEN n % 2 = 0 THEN '' ELSE 'org-' || (n % 50) END, "
        "'id-' || n, 'User' || n || '@x.io', 'user' || n || '@x.io', 'u' || n || '@x.io', "
        "ARRAY['u' || n || '@x.io'], n % 100 <> 1, false, '{}' FROM generate_series(1, 20000) AS n"
    )
    await admin.execute("ANALYZE loom.scim_users")
    reads = [
        *await _statements(lambda: pg_scim.any_deactivated(["id-2"], "org-1", ["id-1"])),
        *await _statements(lambda: pg_scim.states_in(["id-2"], "org-1", ["id-1"], 10)),
        *await _statements(lambda: pg_scim.deactivated_among([("", "id-2"), ("org-1", "id-1")])),
    ]
    assert len(reads) == 3
    for sql, args in reads:
        plan = "\n".join(r[0] for r in await admin.fetch("EXPLAIN " + sql, *args))
        assert re.search(r"\bscim_users_pkey\b", plan), plan
