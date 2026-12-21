"""The sign-in, account and identity reads of the namespace registry: under the Postgres
authority each reads the Postgres head and sends no ClickHouse statement on the registry's
mirror; under ClickHouse-only each sends its ClickHouse statement and opens no Postgres
connection. The SQL itself runs in tests/integration/test_registry_reads_pg.py."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any, cast

import pytest
from fastapi import HTTPException, Request

from server import boot
from server.auth import (
    agents,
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
from server.core import ch, grant_cache, pg
from server.core.errors import NotFoundError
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
from server.identity.store import namespaces, retention
from server.memory.app import served_reads
from tests.unit._registry_seams import Seams, install

ORG = "acme"
# The sharing summary's read of the caller's grants, from ClickHouse or, under Postgres,
# from the grants' head: it holds one, whose visibility the summary then reads.
_MY_GRANTS = "SELECT namespace, role, granted_at"


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Iterator[Seams]:
    out = install(monkeypatch)
    out.answers = {_MY_GRANTS: [{"namespace": "ns", "role": "viewer", "granted_at": None}]}
    out.pg_answers = dict(out.answers)
    monkeypatch.setattr(ch.get_client(), "_client", object())  # connected
    namespace_kinds.reset_cache()
    namespace_visibility.reset()
    yield out
    namespace_kinds.reset_cache()
    namespace_visibility.reset()


@contextlib.asynccontextmanager
async def _held(*args: Any) -> AsyncIterator[None]:
    yield


async def _nothing(*args: Any, **kwargs: Any) -> None:
    return None


async def _refused(*args: Any, **kwargs: Any) -> bool:
    return False


async def _caller(request: Any) -> tuple[str, str]:
    return "ann", ORG


async def _spellings(org: str, subject: str) -> list[str]:
    return [subject]


async def _none_served(org: str, namespaces: list[str]) -> dict[str, int]:
    return {}


@pytest.fixture(autouse=True)
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the reads call beside the registry: no password hash, claim, link or data, and
    a caller of the sharing summary."""
    monkeypatch.setattr(login, "verify_as_unknown", _nothing)
    monkeypatch.setattr(me_callers, "caller_identity", _caller)
    monkeypatch.setattr(me_callers, "lowered_aliases", _spellings)
    monkeypatch.setattr(served_reads, "served_7d_by_namespace", _none_served)
    monkeypatch.setattr(jit, "holds_state", _refused)
    monkeypatch.setattr(sso_links, "link", _nothing)
    monkeypatch.setattr(agents, "account_change", _held)
    monkeypatch.setattr("server.auth.grant_claims.account_change", _held)


def _reads() -> dict[str, Callable[[], Awaitable[Any]]]:
    client = ch.get_client()
    return {
        "namespaces.fetch_row": lambda: namespaces.fetch_row(ORG, "ns"),
        "namespaces.classifications": lambda: namespaces.classifications(ORG, ["ns"]),
        "namespaces.is_active": lambda: namespaces.is_active(ORG, "ns"),
        "namespaces.holds_account": lambda: namespaces.holds_account(ORG, "ann"),
        "namespaces.active_kind": lambda: namespaces.active_kind(ORG, "ns"),
        "namespaces.account_handle": lambda: namespaces.account_handle(ORG, "Ann"),
        "namespaces.holds_login_email": lambda: namespaces.holds_login_email(ORG, "a@x.io"),
        "namespaces.labels": lambda: namespaces.labels(ORG, ["ns"]),
        "namespaces.switch": lambda: namespaces.switch(ORG, "ns", "link_suggestions"),
        "identity_index.named": lambda: identity_index.named(ORG, "a@x.io"),
        "identity_index.holds_registry_rows": lambda: identity_index.holds_registry_rows(ORG),
        "jit.registry_row": lambda: jit.registry_row(ORG, "ns"),
        "jit.accounts_naming": lambda: jit.accounts_naming(ORG, "a@x.io"),
        "machines.active_namespaces": lambda: machines.active_namespaces(ORG, ["ns"]),
        "org_claims._account_exists": lambda: org_claims._account_exists(ORG, "ns"),
        "personal_namespace.namespace_owner": lambda: personal_namespace.namespace_owner(
            client, ORG, "ns"
        ),
        "self_signup.email_in_use": lambda: self_signup.email_in_use(client, ORG, "a@x.io"),
        "agents._made": lambda: agents._made(ORG, "trust"),
        "default_namespace._warn_on_stranded_namespaces": lambda: (
            default_namespace._warn_on_stranded_namespaces(client, ORG, "local")
        ),
        "boot.warn_collection_named_namespaces": boot.warn_collection_named_namespaces,
        "hygiene._gc_memoryless_explicit": lambda: hygiene._gc_memoryless_explicit(
            client, org=ORG, names=("ns",), include_registered=False, exclude_prefixes=()
        ),
        "account_admin._account_naming": lambda: account_admin._account_naming("a@x.io"),
        "grants._enforce_code_ceiling": lambda: grants._enforce_code_ceiling(ORG, "ns", "admin"),
        "namespace.handle_namespace_list": lambda: namespace.handle_namespace_list(
            NamespaceListInput(org=ORG, tags=["t"])
        ),
        "namespace_visibility.visibility_map": lambda: namespace_visibility.visibility_map(
            ORG, ["ns"]
        ),
        "namespace_kinds.kind_map": lambda: namespace_kinds.kind_map(ORG, fail_closed=True),
        "login._check_credentials": lambda: login._check_credentials("a@x.io", "pw", ORG),
        "namespace_membership._namespace_meta": lambda: namespace_membership._namespace_meta(
            client, ORG, ["ns"]
        ),
        "sso_links.link_live": lambda: sso_links.link_live("a@x.io", [(ORG, "ns")], "admin"),
        "sso_links.attest_domain": lambda: sso_links.attest_domain("a@x.io", ORG, "ann", {}),
        "me_routes.me_sharing_summary": lambda: me_routes.me_sharing_summary(cast(Request, None)),
    }


@pytest.mark.parametrize("name", sorted(_reads()))
async def test_under_postgres_each_read_asks_the_head(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    await _reads()[name]()
    assert seams.registry_reads() == []
    assert any("FROM loom.namespaces" in sql for sql in seams.pg), seams.pg


@pytest.mark.parametrize("name", sorted(_reads()))
async def test_under_clickhouse_only_each_read_sends_its_statement(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await _reads()[name]()
    assert seams.pg == []
    assert seams.registry_reads(), seams.ch


async def test_a_name_the_head_holds_is_taken_at_sign_up(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"org": ORG, "namespace": "taken", "owner_email": "ann"}]
    signup = self_signup.SelfSignupInput(email="b@x.io", password="p" * 16, namespace="taken")
    with pytest.raises(HTTPException) as refused:
        await self_signup._claim_checked(signup, ORG, "taken", "taken", ch.get_client())
    assert refused.value.status_code == 409
    agent = self_signup.AgentSignupInput(name="bot")
    with pytest.raises(HTTPException) as refused:
        await self_signup._provision_agent(agent, None, ORG, "taken")
    assert refused.value.status_code == 409
    assert seams.registry_reads() == []


async def test_a_join_of_a_name_the_head_lacks_answers_as_absent(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    join = NamespaceJoinInput(org=ORG, namespace="gone", role="viewer")
    with pytest.raises(NotFoundError):
        await namespace_membership._join(join, "ann", [])
    assert seams.registry_reads() == [] and seams.pg


async def test_an_agent_name_another_trust_holds_is_refused(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"active": True, "tags": [agents.tag("other")], "owner_email": "x"}]
    with pytest.raises(machines.Refused):
        await agents.ensure_namespace({"org": ORG, "name": "trust"}, "bot")
    assert seams.registry_reads() == []


async def test_the_auth_off_bootstrap_reads_the_head(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(default_namespace, "_bootstrapped", False)
    seams.rows = [{"org": ORG, "namespace": "local", "active": True}]
    await default_namespace.ensure_default_namespace_cached()
    assert default_namespace._bootstrapped
    assert seams.registry_reads() == [] and seams.pg


async def test_a_visibility_heard_of_is_read_again(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"namespace": "ns", "visibility": "public"}]
    assert await namespace_visibility.visibility_map(ORG, ["ns"]) == {"ns": "public"}
    seams.rows = [{"namespace": "ns", "visibility": "private"}]
    assert await namespace_visibility.visibility_map(ORG, ["ns"]) == {"ns": "public"}
    grant_cache._namespace_changed(ORG, "ns")
    assert await namespace_visibility.visibility_map(ORG, ["ns"]) == {"ns": "private"}
    seams.rows = [{"namespace": "ns", "visibility": "public"}]
    grant_cache._namespace_changed(ORG, None)  # a move that names no row
    assert await namespace_visibility.visibility_map(ORG, ["ns"]) == {"ns": "public"}


async def test_a_visibility_read_that_heard_a_change_keeps_nothing(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"namespace": "ns", "visibility": "public"}]

    async def fetch_then_hear(sql: str, *args: Any) -> list[dict[str, Any]]:
        rows = await seams.fetch(sql, *args)
        grant_cache._namespace_changed(ORG, "ns")  # a write committed while it read
        return rows

    monkeypatch.setattr(pg, "fetch", fetch_then_hear)
    assert await namespace_visibility.visibility_map(ORG, ["ns"]) == {"ns": "public"}
    monkeypatch.setattr(pg, "fetch", seams.fetch)
    seams.rows = [{"namespace": "ns", "visibility": "private"}]
    assert await namespace_visibility.visibility_map(ORG, ["ns"]) == {"ns": "private"}


async def test_a_read_naming_text_postgres_cannot_store_matches_nothing(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"namespace": "ns", "owner_email": "ann"}]
    assert await namespaces.account_handle(ORG, "a\x00b") is None
    assert not await namespaces.holds_login_email(ORG, "\ud800@x.io")
    assert await login._check_credentials("a\x00b", "pw", ORG) is None
    assert seams.pg == []


async def test_a_read_pairing_keys_by_position_drops_a_whole_key_postgres_cannot_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org and namespace lists stay aligned: no read pairs one key's org with another
    key's namespace."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    sent: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(args)
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    keys = [(ORG, "alice"), ("bad\x00org", "x"), (ORG, "bob")]
    await retention.namespace_days(keys)
    await sso_links.link_live("a@x.io", keys, "admin")
    assert sent == [([ORG, ORG], ["alice", "bob"]), ("a@x.io", [ORG, ORG], ["alice", "bob"])]
