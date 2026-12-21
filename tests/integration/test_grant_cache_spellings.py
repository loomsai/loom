"""The claim cap's grant read: which tied spellings set the rank, under ClickHouse-only and
under the Postgres authority, where the same rows in the heads give the same grant map.

An active account whose email is verified ties its login handle and email as
one person, so a grant under either counts. The email is verified when the
account has no password (an SSO account) or is linked to it in `loom.sso_links`.
A password account's unverified email only caps. A deactivated account's pair,
and a released account's `released_aliases`, still tie the spellings, but only
to cap: their revoked rows cap a token's claim, their live grants never admit it.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import grant_cache, pg
from server.core.repo_base import _default_client
from server.settings import settings
from tests.integration._pg_database import own_database

# The ClickHouse half: under the Postgres authority `_read` reads the heads, which the `org`
# fixture does not write.
clickhouse_authority = pytest.mark.skipif(
    pg.enabled(), reason="the ClickHouse-only read; the Postgres half follows"
)

# (subject, its ranks, the spellings it holds, those that only cap); `{org}` is the org.
CASES = [
    # an active account: one person
    ("h", {"live": 2, "gone": 0}, ["h", "h", "h@x"], []),
    # an unverified email: caps, never admits
    ("u", {"live": 0, "gone": 0}, ["u"], ["u", "u@x"]),
    # a linked email: verified, one person
    ("l", {"live": 2, "gone": 0}, ["l", "l", "l@{org}.x"], []),
    # deactivated: caps, never admits
    ("d", {"live": 0, "gone": 0}, ["d"], ["d", "d@x"]),
    # released: caps, never admits
    ("r", {"live": 0, "gone": 0}, ["r"], ["r", "r@x"]),
    # a spelling's own grants count
    ("r@x", {"live": 2, "gone": 0}, ["r@x"], ["r", "r@x"]),
    # the row's current owner is not the released person
    ("q", {}, ["q"], ["q", "q@x"]),
    # nor is the released person its owner
    ("admin", {"live": 2, "gone": 0}, ["admin", "admin", "admin@x"], []),
    # three rows, each read: a verified account, an unverified one, a release that kept m
    (
        "m",
        {"m-held": 2, "m-capped": 0, "m-released": 0},
        ["m", "m", "m@x"],
        ["m", "m2@x", "m-old@x"],
    ),
]
_FIELDS = ("subject", "ranks", "held", "capping")


def _linked(org: str) -> str:
    """The linked account's email, one of the org's own: `loom.sso_links` is keyed by
    email."""
    return f"l@{org}.x"


def _accounts(org: str) -> list[dict[str, Any]]:
    def account(namespace: str, owner: str, contact: str, **over: Any) -> dict[str, Any]:
        row = {"namespace": namespace, "owner_email": owner, "contact_email": contact}
        return {**row, "password_hash": "", "active": True, "released_aliases": [], **over}

    return [
        account("h", "h", "h@x"),
        # A password account, never linked: its email is unverified.
        account("u", "u", "u@x", password_hash="x"),
        # A password account linked to its email: verified.
        account("l", "l", _linked(org), password_hash="x"),
        account("d", "d", "d@x", active=False),
        account("r", "", "", active=False, released_aliases=["r", "r@x"]),
        # Released, then re-registered by an admin: its owner is not the released person.
        account("q", "admin", "admin@x", released_aliases=["q", "q@x"]),
        # One person's two accounts, the second's email unverified, and a released row that
        # kept the person's handle beside another spelling.
        account("m1", "m", "m@x"),
        account("m2", "m", "m2@x", password_hash="x"),
        account("m3", "", "", active=False, released_aliases=["m", "m-old@x"]),
    ]


_ACCOUNT_COLUMNS = (
    "namespace",
    "owner_email",
    "contact_email",
    "password_hash",
    "active",
    "released_aliases",
)


def _grants(org: str) -> list[tuple[str, str, bool]]:
    """(namespace, subject, revoked): a live and a revoked writer grant of each spelling,
    and a live one of each of m's rows on a namespace of its own."""
    spellings = ("h@x", "d@x", "r@x", "admin@x", "u@x", _linked(org))
    shared = [(ns, s, ns == "gone") for s in spellings for ns in ("live", "gone")]
    own = [("m-held", "m@x", False), ("m-capped", "m2@x", False), ("m-released", "m-old@x", False)]
    return shared + own


def _expected(
    org: str, ranks: dict[str, int], held: list[str], capping: list[str]
) -> grant_cache.GrantMap:
    named = [s.format(org=org) for s in held]
    return grant_cache.GrantMap(
        ranks=ranks, spellings=frozenset([*named, *capping]), held=tuple(named)
    )


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    client = _default_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    name = f"it-spellings-{uuid.uuid4().hex[:8]}"
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    await client.insert(
        "loom.namespaces",
        [{**a, "org": name, "created_at": now, "updated_at": now} for a in _accounts(name)],
    )
    linked = _linked(name)
    link = {"email": linked, "org": name, "namespace": "l", "linked": 1, "linked_by": "it"}
    await client.insert("loom.sso_links", [{**link, "linked_at": now, "version": 1}])
    grants: list[dict[str, Any]] = [
        {
            "org": name,
            "namespace": namespace,
            "subject": subject,
            "role": "writer",
            "status": "active",
            "granted_at": now,
            "granted_by": "it",
            "revoked_at": now if revoked else None,
            "version": time.time_ns(),
        }
        for namespace, subject, revoked in _grants(name)
    ]
    # The same spelling in another org, where nothing ties it.
    grants.append({**grants[0], "org": f"{name}-other"})
    await client.insert(
        "loom.namespace_grants",
        grants,
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
    try:
        yield name
    finally:
        await client.execute(
            "ALTER TABLE loom.sso_links DELETE WHERE email = {e:String} SETTINGS mutations_sync = 2",
            params={"e": linked},
        )
        for table in ("loom.namespace_grants", "loom.namespaces"):
            for partition in (name, f"{name}-other"):
                await client.execute(
                    f"ALTER TABLE {table} DROP PARTITION {{p:String}}", params={"p": partition}
                )
        await client.disconnect()


@pytest.fixture
async def pg_org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """The same rows in the registry's, the links' and the grants' heads, on a database of
    the test's own (LOOM_PG_DSN) under the Postgres authority, with no ClickHouse."""
    import asyncpg

    name = "spellings"
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        conn = await asyncpg.connect(dsn)
        try:
            await conn.executemany(
                "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
                " password_hash, active, released_aliases) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                [(name, *(a[c] for c in _ACCOUNT_COLUMNS)) for a in _accounts(name)],
            )
            await conn.execute(
                "INSERT INTO loom.sso_links (org, namespace, email, linked, linked_by, linked_at)"
                " VALUES ($1, 'l', $2, true, 'it', now())",
                name,
                _linked(name),
            )
            grants = [(name, *g) for g in _grants(name)]
            await conn.executemany(
                "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_by,"
                " revoked_at) VALUES ($1, $2, $3, 'writer', 'it', CASE WHEN $4 THEN now() END)",
                [*grants, (f"{name}-other", *grants[0][1:])],
            )
        finally:
            await conn.close()
        try:
            yield name
        finally:
            await pg.close_pool()


@clickhouse_authority
@pytest.mark.parametrize(_FIELDS, CASES)
async def test_which_tied_spellings_set_the_rank(
    org: str, subject: str, ranks: dict[str, int], held: list[str], capping: list[str]
) -> None:
    assert await grant_cache._read(org, subject) == _expected(org, ranks, held, capping)


@clickhouse_authority
async def test_a_spelling_tied_in_one_org_is_not_tied_in_another(org: str) -> None:
    # h@x holds a grant in the other org, but h is tied to h@x only in this one.
    assert (await grant_cache._read(f"{org}-other", "h")).ranks == {}
    assert (await grant_cache._read(f"{org}-other", "h@x")).ranks == {"live": 2}


@pytest.mark.parametrize(_FIELDS, CASES)
async def test_under_postgres_the_heads_give_the_same_grant_map(
    pg_org: str, subject: str, ranks: dict[str, int], held: list[str], capping: list[str]
) -> None:
    assert await grant_cache._read(pg_org, subject) == _expected(pg_org, ranks, held, capping)


async def test_under_postgres_a_spelling_tied_in_one_org_is_not_tied_in_another(
    pg_org: str,
) -> None:
    assert (await grant_cache._read(f"{pg_org}-other", "h")).ranks == {}
    assert (await grant_cache._read(f"{pg_org}-other", "h@x")).ranks == {"live": 2}
