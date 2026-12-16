"""An org's own end-user token issuers against a real Postgres (server/auth/org_issuers.py,
the org_token_issuers migration), on a database of the test's own (LOOM_PG_DSN): a row
written and read back field by field, a change that keeps every field it leaves out, a
change of an issuer the org does not have, the index of orgs with an enabled issuer, the cap
on an org's issuers with a create waiting on another's, the delete, and an org's deletion
leaving none of its rows and every other org's."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.auth import org_issuers
from server.core import pg
from server.erasure.store import org_scope
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ISSUER = "https://chat.acme.example"
JWKS = "https://chat.acme.example/.well-known/jwks.json"


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "cell", "")
        org_issuers._STORE.cache.clear()
        org_issuers._STORE.index._reset_for_tests(None, read_age_s=None, due_in_s=0)
        try:
            yield target
        finally:
            org_issuers._STORE.cache.clear()
            org_issuers._STORE.index._reset_for_tests(None, read_age_s=None, due_in_s=0)
            await pg.close_pool()


async def _write(org: str = "acme", issuer: str = ISSUER, **kw: object) -> object:
    fields: dict[str, object] = {"jwks_url": JWKS, "audiences": None, "enabled": None}
    return await org_issuers.write(org, issuer, **(fields | kw))  # type: ignore[arg-type]


async def test_an_issuer_is_written_read_back_and_changed(dsn: str) -> None:
    written = await _write()
    assert written == org_issuers.OrgIssuer(
        org="acme", issuer=ISSUER, jwks_url=JWKS, audiences=(), enabled=True, version=1
    )
    assert await org_issuers.rows("acme") == (written,)
    assert await org_issuers.for_token("acme", ISSUER) == written

    # A change with no jwks_url keeps it, and every field it leaves out.
    changed = await _write(jwks_url=None, audiences=["chat", "support"], enabled=False)
    assert changed == org_issuers.OrgIssuer(
        org="acme",
        issuer=ISSUER,
        jwks_url=JWKS,
        audiences=("chat", "support"),
        enabled=False,
        version=2,
    )
    assert await org_issuers.rows("acme") == (changed,)
    assert await org_issuers.for_token("acme", ISSUER) is None
    again = await _write(jwks_url="https://keys.acme.example/jwks", enabled=True)
    assert again == org_issuers.OrgIssuer(
        org="acme",
        issuer=ISSUER,
        jwks_url="https://keys.acme.example/jwks",
        audiences=("chat", "support"),
        enabled=True,
        version=3,
    )
    assert await org_issuers.for_token("acme", ISSUER) == again
    # A change of an issuer the org does not have writes nothing.
    assert await _write(issuer="https://other.example", jwks_url=None, enabled=True) is None
    assert await org_issuers.rows("acme") == (again,)


async def test_the_index_lists_the_orgs_with_an_enabled_issuer(dsn: str) -> None:
    await _write()
    await _write(issuer="https://second.acme.example", enabled=False)
    await _write(org="beta", enabled=False)
    assert await org_issuers._enabled_orgs() == {"acme"}
    assert [i.issuer for i in await org_issuers.rows("acme")] == [
        ISSUER,
        "https://second.acme.example",
    ]
    assert await org_issuers.for_token("beta", ISSUER) is None
    await _write(org="beta", jwks_url=None, enabled=True)
    assert await org_issuers._enabled_orgs() == {"acme", "beta"}


async def _waits_on_an_advisory_lock(watcher: Any) -> None:
    for _ in range(100):
        if await watcher.fetchval(_ADVISORY_WAITERS):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("no create waited on the org's lock")


_ADVISORY_WAITERS = "SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'advisory'"


async def test_an_org_has_at_most_max_per_org_issuers(dsn: str) -> None:
    import asyncpg

    most = org_issuers.MAX_PER_ORG
    for n in range(most - 1):
        await _write(issuer=f"https://chat-{n}.acme.example")
    # Another create holds the org's lock with the last free place written, uncommitted:
    # a create now waits for it, then counts its row and is refused.
    other, watcher = await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    try:
        tx = other.transaction()
        await tx.start()
        await other.execute(org_issuers._LOCK, "acme")
        last = "https://last.acme.example"
        args = ("acme", last, JWKS, None, None, most)
        assert await other.fetchrow(org_issuers._UPSERT, *args) is not None
        refused = asyncio.create_task(_write())
        await _waits_on_an_advisory_lock(watcher)
        await tx.commit()
        with pytest.raises(org_issuers.TooMany):
            await refused
    finally:
        await other.close()
        await watcher.close()
    held = await org_issuers.rows("acme")
    assert len(held) == most and ISSUER not in [i.issuer for i in held]
    # A change of one it has is no new issuer, with or without a jwks_url.
    changed = await _write(issuer=last, enabled=False)
    assert isinstance(changed, org_issuers.OrgIssuer) and changed.version == 2
    assert await _write(issuer=last, jwks_url=None, enabled=True) is not None
    assert await _write(org="beta") is not None  # another org counts its own


async def test_delete_removes_the_row(dsn: str) -> None:
    await _write()
    assert await org_issuers.delete("acme", ISSUER)
    assert not await org_issuers.delete("acme", ISSUER)
    assert await org_issuers.rows("acme") == ()
    assert await org_issuers._enabled_orgs() == frozenset()


async def test_an_orgs_deletion_leaves_none_of_its_issuers(dsn: str) -> None:
    await _write()
    await _write(issuer="https://second.acme.example")
    await _write(org="beta")
    assert (await org_scope.pg_counts("acme"))["pg:loom.org_token_issuers"] == 2
    (batch,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.org_token_issuers"]
    # One row a batch, so the second starts past the first's key.
    async with pg.connection() as conn, conn.transaction():
        n, _, after = await org_scope.delete_pg_batch(conn, "acme", batch, None, 1)
        assert (n, after) == (1, [ISSUER])
        while n:
            n, _, after = await org_scope.delete_pg_batch(conn, "acme", batch, after, 1)
    assert "pg:loom.org_token_issuers" not in await org_scope.pg_counts("acme")
    assert (await org_scope.pg_counts("beta"))["pg:loom.org_token_issuers"] == 1
