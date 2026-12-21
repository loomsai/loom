"""The sign-in, account and identity reads of the namespace registry under the Postgres
authority, on a database of the test's own (LOOM_PG_DSN) and no ClickHouse: each answers
from the registry's Postgres head as its ClickHouse statement answers from the mirror,
and, under a verified listener, a change another process announces reaches the cached
kinds and visibilities by name, and a move that names no row drops the org's."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any, cast

import asyncpg
import pytest
from fastapi import HTTPException, Request

from server import boot
from server.auth import (
    agents,
    aliases,
    default_namespace,
    identity_index,
    jit,
    login,
    machines,
    org_claims,
    personal_namespace,
    self_signup,
    sso_links,
)
from server.cli import hygiene
from server.core import (
    ch,
    grant_cache,
    pg,
    pg_generations,
    pg_grants,
    pg_listen,
    pg_mirrors,
    pg_registry,
)
from server.core.errors import NotFoundError, ValidationError
from server.core.grant_cache import NAMESPACES
from server.identity.api.models import NamespaceJoinInput, NamespaceListInput
from server.identity.app import (
    account_admin,
    grants,
    me_callers,
    me_routes,
    namespace,
    namespace_kinds,
    namespace_membership,
    namespace_visibility,
)
from server.identity.store import namespaces
from server.memory.app import served_reads
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG = "registry-reads"
OTHER = "registry-reads-other"

ROWS: list[dict[str, Any]] = [
    {
        "org": ORG,
        "namespace": "alice",
        "owner_email": "Alice",
        "contact_email": "alice@example.com",
        "password_hash": "stored-hash",
        "tags": ["team", agents.tag("trust")],
        "visibility": "public",
        "classification": "restricted",
        "title": "Alice's",
        "user_corrections": True,
        "link_suggestions": False,
    },
    {
        "org": ORG,
        "namespace": "bob",
        "owner_email": "bob",
        "contact_email": "bob@example.com",
        "kind": "code",
    },
    {
        "org": ORG,
        "namespace": "gone",
        "owner_email": "Alice",
        "contact_email": "alice@example.com",
        "password_hash": "stored-hash",
        "active": False,
    },
    # Addresses the router keys after NFKC and lower-casing: fullwidth, and not ASCII.
    {
        "org": ORG,
        "namespace": "col-stray",
        "owner_email": "carol",
        "contact_email": "ＣＡＲＯＬ@example.com",
    },
    {
        "org": ORG,
        "namespace": "personal-dan",
        "owner_email": "dan",
        "contact_email": "Dän@example.com",
    },
    {"org": OTHER, "namespace": "erin", "contact_email": "erin@example.com"},
    # A trust's agent namespace, released.
    {
        "org": ORG,
        "namespace": agents.namespace("trust", "bot"),
        "owner_email": "",
        "tags": [agents.tag("trust")],
        "active": False,
    },
]


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        # The database has no sender: a write owes its delivery and does not wait for it.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        grant_cache.clear()
        namespace_kinds.reset_cache()
        namespace_visibility.reset()
        try:
            await pg_registry.write(ROWS)
            yield target
        finally:
            grant_cache.clear()
            namespace_kinds.reset_cache()
            namespace_visibility.reset()
            await pg.close_pool()


async def test_each_read_answers_from_the_head(dsn: str) -> None:
    assert (await namespaces.fetch_row(ORG, "alice") or {})["title"] == "Alice's"
    assert await namespaces.fetch_row(ORG, "nobody") is None
    assert await namespaces.classifications(ORG, ["alice", "bob", "nobody"]) == {
        "alice": "restricted",
        "bob": "standard",
    }
    assert await namespaces.is_active(ORG, "alice")
    assert not await namespaces.is_active(ORG, "gone")
    assert await namespaces.holds_account(ORG, "Alice")
    assert not await namespaces.holds_account(ORG, "alice")  # owner_email matched as stored
    assert not await namespaces.holds_account(OTHER, "Alice")
    assert await namespaces.active_kind(ORG, "bob") == "code"
    assert await namespaces.active_kind(ORG, "gone") is None
    assert await namespaces.account_handle(ORG, "ALICE") == "Alice"
    assert await namespaces.holds_login_email(ORG, "Alice@Example.com")
    assert not await namespaces.holds_login_email(ORG, "bob@example.com")  # no password
    assert await namespaces.labels(ORG, ["alice", "bob"]) == {
        "alice": {"title": "Alice's", "description": ""}
    }
    assert await namespaces.switch(ORG, "alice", "user_corrections") is True
    assert await namespaces.switch(ORG, "alice", "link_suggestions") is False
    assert await namespaces.switch(ORG, "bob", "user_corrections") is None

    assert await identity_index.named(ORG, " Alice@Example.com ")
    assert await identity_index.named(ORG, "carol@example.com")
    assert await identity_index.named(ORG, "DÄN@example.com")
    assert not await identity_index.named(ORG, "alice@example.co")
    assert not await identity_index.named(ORG, "erin@example.com")
    assert await identity_index.holds_registry_rows(ORG)
    assert not await identity_index.holds_registry_rows("registry-reads-empty")

    assert await jit.registry_row(ORG, "bob") == {
        "active": True,
        "contact_email": "bob@example.com",
        "sso": True,
    }
    accounts = await jit.accounts_naming(ORG, "alice@example.com")
    assert sorted((a["namespace"], a["active"], a["sso"]) for a in accounts) == [
        ("alice", True, False),
        ("gone", False, False),
    ]
    assert await machines.active_namespaces(ORG, ["alice", "gone", "nobody"]) == {"alice"}
    assert await org_claims._account_exists(ORG, "gone")
    assert await personal_namespace.namespace_owner(None, ORG, "alice") == "Alice"
    assert await self_signup.email_in_use(None, ORG, "alice@example.com")
    assert not await self_signup.email_in_use(None, ORG, "bob@example.com")
    assert await agents._made(ORG, "trust") == 1
    assert await default_namespace._stranded_in_head(ORG, "alice") == (2, ["bob", "col-stray"])
    assert await boot.warn_collection_named_namespaces() == ["col-stray"]
    erin = await account_admin._account_naming("erin@example.com") or {}
    assert (erin["org"], erin["namespace"]) == (OTHER, "erin")
    assert await account_admin._account_naming("nobody@example.com") is None
    await grants._enforce_code_ceiling(ORG, "alice", "writer")
    with pytest.raises(ValidationError):
        await grants._enforce_code_ceiling(ORG, "bob", "writer")
    assert await namespace_visibility.visibility_map(ORG, ["alice", "bob"]) == {
        "alice": "public",
        "bob": "private",
    }
    assert await namespace_kinds.kind_map(ORG) == {
        "alice": "memory",
        "bob": "code",
        "gone": "memory",
        "col-stray": "memory",
        "personal-dan": "memory",
        "trust-bot": "memory",
    }
    assert await namespace_kinds.deleted(ORG) == frozenset({"gone", "trust-bot"})
    meta = await namespace_membership._namespace_meta(None, ORG, ["bob", "nobody"])
    assert meta["bob"]["kind"] == "code" and list(meta) == ["bob"]


async def test_the_spellings_a_revocation_reaches_are_read_from_the_head(dsn: str) -> None:
    """`aliases.spellings` with no ClickHouse: the active accounts of the org with an
    address, tied by their handle or their address with ASCII letters folded, an
    unverified address too."""
    await pg_registry.write(
        [
            # An inactive account, whose address no active row holds.
            {
                "org": ORG,
                "namespace": "left",
                "owner_email": "frank",
                "contact_email": "frank@example.com",
                "active": False,
            },
            # A stored address that spells a service account's subject.
            {
                "org": ORG,
                "namespace": "u-rae",
                "owner_email": "u-rae",
                "contact_email": "sa:ci@example.com-0a1b2c",
            },
        ]
    )
    # A handle in another case: itself, the owner as stored, the address.
    assert await aliases.spellings(ORG, "ALICE") == ["ALICE", "Alice", "alice@example.com"]
    # An address in another case: itself, its lower case, the owner.
    typed = "Alice@Example.COM"
    assert await aliases.spellings(ORG, typed) == [typed, "alice@example.com", "Alice"]
    assert await aliases.spellings(ORG, "bob") == ["bob", "bob@example.com"]
    # A stored address in another case is tied by its lower-case spelling.
    assert await aliases.spellings(ORG, "dän@example.com") == [
        "dän@example.com",
        "dan",
        "Dän@example.com",
    ]
    # An inactive row ties nothing, by its handle or by its address.
    assert await aliases.spellings(ORG, "frank") == ["frank"]
    assert await aliases.spellings(ORG, "frank@example.com") == ["frank@example.com"]
    # Another org's account ties nothing here, and this org's nothing there.
    assert await aliases.spellings(ORG, "erin@example.com") == ["erin@example.com"]
    assert await aliases.spellings(OTHER, "Alice") == ["Alice"]
    # Letters outside ASCII are not folded, as ClickHouse's lower() leaves them: the
    # fullwidth address is tied by its handle and not by its ASCII spelling.
    assert await aliases.spellings(ORG, "carol@example.com") == ["carol@example.com"]
    assert await aliases.spellings(ORG, "carol") == ["carol", "ＣＡＲＯＬ@example.com"]
    # An address that spells another principal is that principal's name.
    assert await aliases.spellings(ORG, "u-rae") == ["u-rae"]
    assert await aliases.spellings(ORG, "sa:ci@example.com-0a1b2c") == ["sa:ci@example.com-0a1b2c"]
    # No account: the subject alone, and an address's lower case.
    assert await aliases.spellings(ORG, "Nobody@Example.com") == [
        "Nobody@Example.com",
        "nobody@example.com",
    ]


@pytest.fixture
def clickhouse_beside(monkeypatch: pytest.MonkeyPatch) -> None:
    """ClickHouse as the reads beside the head see it: no row is stored."""

    async def query_all(client: Any, sql: str, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    async def query_one(client: Any, sql: str, *args: Any, **kwargs: Any) -> None:
        return None

    async def caller(request: Any) -> tuple[str, str]:
        return "ann", ORG

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject]

    async def none_served(org: str, names: list[str]) -> dict[str, int]:
        return {}

    @contextlib.asynccontextmanager
    async def held(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(ch.CHClient, "query_all", query_all)
    monkeypatch.setattr(ch.CHClient, "query_one", query_one)
    monkeypatch.setattr(ch.get_client(), "_client", object())  # connected
    monkeypatch.setattr(me_callers, "caller_identity", caller)
    monkeypatch.setattr(me_callers, "lowered_aliases", spellings)
    monkeypatch.setattr(served_reads, "served_7d_by_namespace", none_served)
    monkeypatch.setattr(agents, "account_change", held)


async def test_the_reads_beside_other_stores_answer_from_the_head(
    dsn: str, clickhouse_beside: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The caller's grants are Postgres heads under the authority, as the registry is.
    await pg_grants.write(
        [{"org": ORG, "namespace": n, "subject": "ann", "role": "viewer"} for n in ("alice", "bob")]
    )
    summary = await me_routes.me_sharing_summary(cast(Request, None))
    shown = cast(list[dict[str, Any]], summary["namespaces"])
    assert {r["namespace"]: r["visibility"] for r in shown} == {
        "alice": "public",
        "bob": "private",
    }
    with pytest.raises(NotFoundError):
        await namespace_membership._join(
            NamespaceJoinInput(org=ORG, namespace="gone", role="viewer"), "ann", []
        )
    with pytest.raises(ValidationError):  # a code namespace takes no writer
        await namespace_membership._join(
            NamespaceJoinInput(org=ORG, namespace="bob", role="writer"), "ann", []
        )
    with pytest.raises(machines.Refused, match="released"):
        await agents.ensure_namespace({"org": ORG, "name": "trust"}, "bot")
    signup = self_signup.SelfSignupInput(email="b@x.io", password="p" * 16, namespace="alice")
    with pytest.raises(HTTPException) as refused:
        await self_signup._claim_checked(signup, ORG, "alice", "alice", ch.get_client())
    assert refused.value.status_code == 409
    agent = self_signup.AgentSignupInput(name="bob")
    with pytest.raises(HTTPException) as refused:
        await self_signup._provision_agent(agent, cast(Request, None), ORG, "bob")
    assert refused.value.status_code == 409
    left = await hygiene._gc_memoryless_explicit(
        ch.get_client(),
        org=ORG,
        names=("alice", "gone", "nobody"),
        include_registered=False,
        exclude_prefixes=(),
    )
    assert left == ["nobody"]


async def test_the_auth_off_bootstrap_provisions_only_a_missing_or_inactive_row(
    dsn: str, clickhouse_beside: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    provisioned: list[str] = []

    async def provision(**row: Any) -> None:
        provisioned.append(row["namespace"])

    monkeypatch.setattr(self_signup, "provision_account", provision)
    monkeypatch.setattr(settings, "self_signup_org", ORG)
    for name in ("alice", "gone"):
        monkeypatch.setattr(settings, "default_namespace", name)
        monkeypatch.setattr(default_namespace, "_bootstrapped", False)
        await default_namespace.ensure_default_namespace_cached()
        assert default_namespace._bootstrapped
    assert provisioned == ["gone"]


async def test_sign_in_reads_a_password_account_by_email_then_by_name(dsn: str) -> None:
    by_email = await login._head_credentials("alice@example.com", ORG)
    assert [r["namespace"] for r in by_email] == ["alice"]
    by_name = await login._head_credentials("alice", ORG)
    assert [r["namespace"] for r in by_name] == ["alice"]
    assert await login._head_credentials("bob@example.com", ORG) == []  # no password
    assert await login._head_credentials("gone", ORG) == []


async def test_the_namespace_list_pages_filters_and_hides_what_its_caller_cannot_read(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A caller who reads no collection, and whom the restricted gate refuses `hidden`.
    async def none_readable(auth: Any, org: str) -> list[str]:
        return []

    hidden: list[str] = []

    async def refused(org: str) -> list[str]:
        return hidden

    caller = SimpleNamespace(has_role=lambda role: False)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: caller)
    monkeypatch.setattr("server.auth.sharing.readable", none_readable)
    monkeypatch.setattr("server.auth.context.restricted_namespaces_hidden_from", refused)
    first = await namespace.handle_namespace_list(NamespaceListInput(org=ORG, limit=2))
    assert [r.namespace for r in first.rows] == ["alice", "bob"]
    rest = await namespace.handle_namespace_list(
        NamespaceListInput(org=ORG, limit=2, cursor=first.next_cursor)
    )
    assert [r.namespace for r in rest.rows] == ["personal-dan"] and rest.next_cursor is None
    tagged = await namespace.handle_namespace_list(
        NamespaceListInput(org=ORG, active_only=False, tags=["team", "a\x00b"])
    )
    assert [r.namespace for r in tagged.rows] == ["alice"]
    assert tagged.rows[0].visibility == "public" and tagged.rows[0].user_corrections is True
    assert tagged.rows[0].link_suggestions is False
    # A namespace the gate refuses is left out; a name Postgres cannot store names no row.
    hidden.extend(["bob", "a\x00b"])
    page = await namespace.handle_namespace_list(NamespaceListInput(org=ORG, limit=2))
    assert [r.namespace for r in page.rows] == ["alice", "personal-dan"]
    assert page.next_cursor is None


async def test_sso_links_name_only_the_accounts_the_head_holds(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.asynccontextmanager
    async def held(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
        yield

    written: list[Any] = []

    async def link(email: str, accounts: list[tuple[str, str]], *args: Any, **kw: Any) -> None:
        written.append(accounts)

    async def write(email: str, accounts: list[tuple[str, str]], *args: Any, **kw: Any) -> None:
        written.append(accounts)

    monkeypatch.setattr("server.auth.grant_claims.account_change", held)
    monkeypatch.setattr(sso_links, "link", link)
    monkeypatch.setattr(sso_links, "_write", write)
    live = await sso_links.link_live(
        "Bob@Example.com", [(ORG, "bob"), (ORG, "alice"), (OTHER, "bob")], "admin"
    )
    assert live == [(ORG, "bob")]
    await sso_links.attest_domain("bob@example.com", ORG, "bob", {})
    await sso_links.attest_domain("alice@example.com", ORG, "Alice", {})  # has a password
    assert written == [[(ORG, "bob")], [(ORG, "bob")]]


@pytest.fixture
async def listener(
    dsn: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[None]:
    """The process's listener, verified, polling only every 30 s: a change seen sooner was
    heard from its notice."""
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 30.0)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 60.0)
    caplog.set_level(logging.INFO, logger=pg_listen.__name__)
    await pg_listen.poll()
    task = pg_listen.start()
    try:
        await _until(
            lambda: any(r.getMessage() == "cache generations: listening" for r in caplog.records)
        )
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def _change_elsewhere(
    dsn: str, name: str, kind: str, visibility: str, *, named: bool
) -> None:
    """What another process's write does: change the row and bump the org's generation in
    one transaction, then announce it, naming the row or not."""
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute(
                "UPDATE loom.namespaces SET kind = $3, visibility = $4 "
                "WHERE org = $1 AND namespace = $2",
                ORG,
                name,
                kind,
                visibility,
            )
            (notice,) = await pg_generations.bump(conn, ORG, [NAMESPACES], name if named else "")
        await conn.execute("SELECT pg_notify($1, $2)", pg_generations.CHANNEL, notice)
    finally:
        await conn.close()


async def _served(name: str) -> tuple[str, str]:
    kinds = await namespace_kinds.kind_map(ORG)
    visibilities = await namespace_visibility.visibility_map(ORG, [name])
    return kinds[name], visibilities[name]


async def test_a_change_another_process_announces_reaches_the_cached_reads(
    dsn: str, listener: None
) -> None:
    assert await _served("alice") == ("memory", "public")
    await _change_elsewhere(dsn, "alice", "code", "private", named=True)
    await _wait_served("alice", ("code", "private"))
    # A move that names no row drops the org's snapshot and every visibility kept for it.
    await _change_elsewhere(dsn, "alice", "memory", "public", named=False)
    await _wait_served("alice", ("memory", "public"))


async def _wait_served(name: str, expected: tuple[str, str]) -> None:
    deadline = time.monotonic() + 5
    while await _served(name) != expected:
        assert time.monotonic() < deadline, await _served(name)
        await asyncio.sleep(0.05)
