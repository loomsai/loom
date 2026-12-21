"""Single sign-on links under the Postgres authority, on a real Postgres (LOOM_PG_DSN) and
ClickHouse (LOOM_CH_HOST), each test in a Postgres database of its own: the upgrade's
one-time step copies every link, unlinked ones too, the newest version of each, and leaves
out one Postgres cannot store, while every read refuses until it has passed; an org's own
sign-in connection reaches only its org's accounts and links, and the deployment's IdP reads
past what a connection wrote and past every row of an org whose connection serves, which
`loom sso adopt` still counts as signing in with SSO; a link and an unlink rewrite the row
in Postgres alone and move the org's grant generation, and a link verifies the account's
email for the alias and grant reads; the people map folds a verified contact email with a
capital past ASCII into its account's handle; and the reads use the table's indexes
(`server/auth/pg_sso_links.py`). The answers ClickHouse-only gives on the same rows:
tests/integration/test_sso_links.py. Every server statement here runs under the Postgres
authority: the run's moved-table check counts any on a copied ClickHouse table but the copy
step's own."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import aliases, org_connections, pg_sso_links, sso_links
from server.core import grant_cache, mode_steps, pg, pg_grants
from server.core.ch import query_tag
from server.identity.app import account_admin
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import ch_client_from_env, register_rows, unique_org

pytestmark = pytest.mark.asyncio

ISSUER = "https://idp.deployment.example"
ORG_ISSUER = "https://idp.acme.example"


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


@pytest.fixture
async def admin(monkeypatch: pytest.MonkeyPatch, ch: Any) -> AsyncIterator[Any]:
    """The server's pool on a migrated database of the test's own and a connection to it;
    each test finds the copy's record itself."""
    import asyncpg

    monkeypatch.setattr(mode_steps, "_passed", set())
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    async with own_database(locale="C") as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        conn = await asyncpg.connect(dsn)
        try:
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()


@pytest.fixture
async def seeded(ch: Any) -> AsyncIterator[list[str]]:
    """The orgs whose links a test writes to ClickHouse, deleted from it afterwards."""
    orgs: list[str] = []
    yield orgs
    if orgs:
        await ch.execute(
            "DELETE FROM loom.sso_links WHERE org IN {orgs:Array(String)}", params={"orgs": orgs}
        )


async def _boot(ch: Any) -> int:
    """The copy as a boot runs it, under the tag the run's moved-table check exempts."""
    with query_tag(f"boot.{sso_links.STEP}"):
        return await mode_steps.run_once(sso_links.STEP, sso_links.copy_step(ch))


async def _grants_copied(admin: Any) -> None:
    """The grants' copy recorded as passed: the speaker check reads their head too, and no
    test here has a grant to copy."""
    await admin.execute(
        "INSERT INTO loom.mode_step_passes (step, passed_at) VALUES ($1, now())", pg_grants.STEP
    )


async def _account(
    ch: Any,
    org: str,
    namespace: str,
    email: str,
    *,
    password: str = "",
    tags: list[str] | None = None,
) -> None:
    """An account of `namespace` in `org` whose contact is `email`: an SSO account, or a
    password account with `password`."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await register_rows(
        ch,
        [
            {
                "org": org,
                "namespace": namespace,
                "owner_email": namespace,
                "contact_email": email,
                "password_hash": password,
                "description": "",
                "tags": tags or [],
                "active": True,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
        ],
    )


def _logged(tag: str) -> list[str]:
    """The ClickHouse statements this process sent under `tag`."""
    client = ch_client_from_env()
    try:
        client.command("SYSTEM FLUSH LOGS query_log")
        rows = client.query(
            "SELECT query FROM system.query_log WHERE type = 'QueryFinish' "
            "AND event_date >= yesterday() AND position(log_comment, {tag:String}) > 0",
            parameters={"tag": tag},
        ).result_rows
    finally:
        client.close()
    return [str(q) for (q,) in rows]


async def test_the_copy_moves_every_link_but_one_postgres_cannot_store(
    admin: Any, ch: Any, seeded: list[str]
) -> None:
    u = uuid.uuid4().hex[:8]
    org = unique_org("sso-copy")
    seeded.append(org)
    at = datetime(2026, 1, 2, 3, 4, 5, 678000)
    alice, bob, carol = (f"{n}-{u}@x.io" for n in ("alice", "bob", "carol"))

    def link(email: str, namespace: str, linked: int, version: int, **row: Any) -> dict[str, Any]:
        return {
            "email": email,
            "org": org,
            "namespace": namespace,
            "linked": linked,
            "linked_by": "op",
            "linked_at": at,
            "version": version,
            "hosted_domain": "",
            "issuer": "",
            **row,
        }

    rows = [
        link(alice, "alice", 1, 1, hosted_domain="x.io", issuer=ISSUER),
        link(alice, "alice", 0, 2, linked_by="unlinker"),  # the newer version stands
        link(bob, "bob", 1, 1, issuer=ORG_ISSUER),
        link(carol, "carol\x00", 1, 1),
    ]
    await ch.insert("loom.sso_links", rows, settings={"async_insert": 0})
    with pytest.raises(mode_steps.StepOpen, match=sso_links.STEP):
        await sso_links.linked(bob)
    # A speaker census in a command refuses until both copies have passed.
    with pytest.raises(mode_steps.StepOpen, match=pg_grants.STEP):
        await aliases.held_by_loom_principal(org, bob)
    await _grants_copied(admin)
    with pytest.raises(mode_steps.StepOpen, match=sso_links.STEP):
        await aliases.held_by_loom_principal(org, bob)
    assert await _boot(ch) >= 2
    stored = await admin.fetch(
        "SELECT * FROM loom.sso_links WHERE org = $1 ORDER BY namespace", org
    )
    when = at.replace(tzinfo=UTC)
    assert [dict(r) for r in stored] == [
        {
            "org": org,
            "namespace": "alice",
            "email": alice,
            "linked": False,
            "linked_by": "unlinker",
            "linked_at": when,
            "hosted_domain": "",
            "issuer": "",
        },
        {
            "org": org,
            "namespace": "bob",
            "email": bob,
            "linked": True,
            "linked_by": "op",
            "linked_at": when,
            "hosted_domain": "",
            "issuer": ORG_ISSUER,
        },
    ]
    assert await sso_links.linked(bob) == [(org, "bob")]
    assert await sso_links.linked(alice) == []
    # The step passed: a second boot copies nothing.
    assert await _boot(ch) == 0


async def _connection_rows(ch: Any, beta: str, acme: str) -> None:
    """Org acme's connection asserts addresses at beta's domain: beta has an SSO account, a
    linked password account and an unlinked one for them, and acme holds an account its
    connection provisioned and a link its connection made."""
    await _account(ch, beta, "u-sso", "sso@b.example")
    await _account(ch, beta, "linked", "linked@b.example", password="argon2-hash")
    await pg_sso_links.write("linked@b.example", [(beta, "linked")], "self", linked=True)
    await _account(ch, beta, "victim", "victim@b.example", password="argon2-hash")
    await _account(ch, beta, "u-other", "other@b.example")
    await _account(ch, acme, "u-victim", "victim@b.example", tags=[sso_links.ORG_SSO_TAG])
    await _account(ch, acme, "carol", "other@b.example", password="argon2-hash")
    await pg_sso_links.write(
        "other@b.example", [(acme, "carol")], "self", linked=True, issuer=ORG_ISSUER
    )
    # An SSO account the deployment's IdP made in acme before acme had a connection, and a
    # link it made there, each the address's only one; beta holds a password account for each.
    await _account(ch, acme, "u-dave", "dave@a.example")
    await _account(ch, beta, "dave", "dave@a.example", password="argon2-hash")
    await _account(ch, acme, "gina", "gina@a.example", password="argon2-hash")
    await pg_sso_links.write("gina@a.example", [(acme, "gina")], "self", linked=True, issuer=ISSUER)
    await _account(ch, beta, "gina", "gina@a.example", password="argon2-hash")
    # frank's beta account has a password and no link: only acme's link names the address.
    await _account(ch, beta, "frank", "frank@b.example", password="argon2-hash")
    await _account(ch, acme, "frank", "frank@b.example", password="argon2-hash")
    await pg_sso_links.write(
        "frank@b.example", [(acme, "frank")], "self", linked=True, issuer=ORG_ISSUER
    )


@pytest.mark.parametrize("acme_serves", [True, False])  # False: disabled or deleted since
async def test_a_connection_and_the_deployments_idp_each_read_their_own_view(
    admin: Any, ch: Any, monkeypatch: pytest.MonkeyPatch, acme_serves: bool
) -> None:
    await _boot(ch)
    beta, acme = unique_org("sso-beta"), unique_org("sso-acme")

    async def closed() -> frozenset[str]:
        return frozenset({acme} if acme_serves else ())

    monkeypatch.setattr(org_connections, "closed_orgs", closed)
    await _connection_rows(ch, beta, acme)
    # acme's connection reaches only what acme holds.
    for email in ("sso@b.example", "linked@b.example"):
        assert await sso_links.reaching(email, org=acme) == []
    assert await sso_links.reaching("victim@b.example", org=acme) == [(acme, "u-victim")]
    assert await sso_links.reaching("other@b.example", org=acme) == [(acme, "carol")]
    assert await sso_links.unlinked_accounts("victim@b.example", org=acme) == []
    # The deployment's IdP, within beta for a personal sign-in, and across orgs.
    assert await sso_links.reaching("linked@b.example", platform_org=beta) == [(beta, "linked")]
    assert await sso_links.reaching("other@b.example") == [(beta, "u-other")]
    # acme's provisioned account never captures victim's sign-in: beta's password account is
    # offered for a link instead.
    assert await sso_links.reaching("victim@b.example") == []
    unlinked = await sso_links.unlinked_accounts("victim@b.example")
    assert [(a["org"], a["namespace"]) for a in unlinked] == [(beta, "victim")]
    emails = ["victim@b.example", "other@b.example", "sso@b.example", "frank@b.example"]
    assert await sso_links.reached_by_sso(emails) == {
        "other@b.example": True,
        "sso@b.example": True,
    }
    # Every row of an org whose connection serves is out of the deployment IdP's view.
    dave = await sso_links.reaching("dave@a.example")
    assert dave == ([] if acme_serves else [(acme, "u-dave")])
    gina = await pg_sso_links.reached(["gina@a.example"], await sso_links.reach(""))
    assert gina == (set() if acme_serves else {("gina@a.example", acme)})
    # An adoption skips an address with an SSO account or link in such an org, as
    # ClickHouse-only does: turning the connection off brings that one back. While the
    # connection serves, the reason advises no password link, which would do the same.
    plan = await account_admin.adopt_plan("a.example", beta)
    skip = (
        "already signs in with SSO through an org's own connection"
        if acme_serves
        else "already signs in with SSO; link by its password instead"
    )
    assert {(p["email"], p["skip"]) for p in plan} == {
        ("dave@a.example", skip),
        ("gina@a.example", skip),
    }
    # An operator's adoption reads every password account at the domain no link reaches.
    found = await sso_links.unlinked_in_domain("b.example", beta)
    assert [(a["contact_email"], a["namespace"]) for a in found] == [
        ("frank@b.example", "frank"),
        ("victim@b.example", "victim"),
    ]


async def test_a_link_and_an_unlink_write_postgres_alone_and_verify_the_email(
    admin: Any, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none_closed() -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(org_connections, "closed_orgs", none_closed)
    await _boot(ch)
    await _grants_copied(admin)
    u = uuid.uuid4().hex[:8]
    org = unique_org("sso-link")
    eve = f"eve-{u}@x.io"
    tag = f"test.sso_links_pg.{u}"
    await _account(ch, org, "eve", eve, password="argon2-hash")

    async def generation() -> int:
        found = await admin.fetchval(
            "SELECT generation FROM loom.cache_generations WHERE org = $1 AND kind = $2",
            org,
            grant_cache.GRANTS,
        )
        return int(found or 0)

    with query_tag(tag):
        assert await aliases.verified_spellings(org, eve) == [eve]  # anyone could type it
        assert not await aliases.held_by_loom_principal(org, eve)
        before = await generation()
        await sso_links.link(eve.upper(), [(org, "eve")], "self", issuer=ISSUER)
        row = dict(await admin.fetchrow("SELECT * FROM loom.sso_links WHERE org = $1", org))
        assert row.pop("linked_at") <= datetime.now(UTC)
        assert row == {
            "org": org,
            "namespace": "eve",
            "email": eve,
            "linked": True,
            "linked_by": "self",
            "hosted_domain": "",
            "issuer": ISSUER,
        }
        assert await generation() > before
        assert "eve" in await aliases.verified_spellings(org, eve)
        assert "eve" in (await grant_cache._read(org, eve)).held
        assert await aliases.held_by_loom_principal(org, eve)
        assert await sso_links.reaching(eve) == [(org, "eve")]
        # A release drops the link; the row stays, unlinked.
        await sso_links.forget_account(org, "eve", "release")
        assert (
            await admin.fetchval(
                "SELECT linked FROM loom.sso_links WHERE org = $1 AND email = $2", org, eve
            )
            is False
        )
        assert await sso_links.linked(eve) == []
        assert await aliases.verified_spellings(org, eve) == [eve]
        assert "eve" not in (await grant_cache._read(org, eve)).held
        assert not await aliases.held_by_loom_principal(org, eve)
    assert not [q for q in _logged(tag) if "sso_links" in q]


async def test_the_people_map_folds_a_capital_past_ascii_into_the_accounts_handle(
    admin: Any, ch: Any
) -> None:
    """A grant under a verified contact email folds into its account's handle, a capital
    past ASCII matched as ClickHouse's lowerUTF8 matches it."""
    from server.identity.store import grants

    await _boot(ch)
    u = uuid.uuid4().hex[:8]
    org = unique_org("sso-people")
    email = f"Ünal-{u}@x.io"
    await _account(ch, org, f"unal-{u}", email)
    await admin.execute(
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role) "
        "VALUES ($1, 'team', $2, 'reader')",
        org,
        email.upper(),
    )
    assert await grants._persons(org, ["team"]) == ([email.upper()], [f"unal-{u}"])


async def _statements(call: Callable[[], Awaitable[Any]]) -> list[tuple[str, tuple[Any, ...]]]:
    """Each Postgres statement `call` sends, with its arguments, run as it is."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    real = pg.fetch

    async def recording(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return await real(sql, *args)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pg, "fetch", recording)
        await call()
    return [(sql, args) for sql, args in sent if "mode_step_passes" not in sql]


async def test_the_read_by_email_and_the_unlink_by_account_use_the_tables_indexes(
    admin: Any, ch: Any
) -> None:
    await _boot(ch)
    await admin.execute(
        "INSERT INTO loom.sso_links (org, namespace, email, linked, linked_by, linked_at) "
        "SELECT 'org' || (n % 50), 'ns' || n, 'u' || n || '@x.io', true, 'op', now() "
        "FROM generate_series(1, 20000) AS n"
    )
    await admin.execute("ANALYZE loom.sso_links")
    ((sql, args),) = await _statements(lambda: sso_links.linked("u77@x.io"))
    reads = {
        "sso_links_by_email": (sql, args),
        # A release's unlink of every email linked to the account.
        "sso_links_pkey": (pg_sso_links._FORGET, ("org27", "ns77", "op")),
    }
    for index, (sql, args) in reads.items():
        plan = "\n".join(r[0] for r in await admin.fetch("EXPLAIN " + sql, *args))
        assert re.search(rf"\b{index}\b", plan), (index, plan)
