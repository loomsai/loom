"""A password on an org host signs in only to that org's account, against a real ClickHouse
(LOOM_CELL unset, the ClickHouse authority): one person with accounts in two orgs under one
password signs in to the host's org, a host of an org they have no account in answers
as wrong credentials, and the deployment's own host reads the accounts of
LOOM_SELF_SIGNUP_ORG alone. Needs LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.auth import login, org_host
from server.auth.passwords import hash_password_off_loop
from server.core.ch import get_client
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

PASSWORD = "a long enough password"


@pytest.fixture(autouse=True)
async def ch(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


async def _account(ch: Any, org: str, email: str, password_hash: str) -> None:
    await ch.execute(
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, "
        "password_hash, active) VALUES ({org:String}, {ns:String}, {email:String}, "
        "{email:String}, {hash:String}, 1)",
        params={"org": org, "ns": f"{org}-alice", "email": email, "hash": password_hash},
    )


async def _sign_in(email: str, host_org: str = "") -> Any:
    bound = org_host.bind(host_org)
    try:
        return await login.resolve_user_credentials(email, PASSWORD)
    finally:
        org_host.unbind(bound)


async def test_a_password_signs_in_to_the_host_org_account(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    beta, acme, gamma = unique_org("beta"), unique_org("acme"), unique_org("gamma")
    email = f"alice-{uuid.uuid4().hex[:8]}@example.test"
    password_hash = await hash_password_off_loop(PASSWORD)
    await _account(ch, beta, email, password_hash)
    await _account(ch, acme, email, password_hash)
    on_acme = await _sign_in(email, acme)
    assert on_acme is not None and on_acme[1] == acme
    assert on_acme[2] == [f"{acme}-alice"]
    on_beta = await _sign_in(email, beta)
    assert on_beta is not None and on_beta[1] == beta
    assert await _sign_in(email, gamma) is None
    # The deployment's own host reads one org's accounts: the self-signup org's.
    monkeypatch.setattr(settings, "self_signup_org", beta)
    on_deployment = await _sign_in(email)
    assert on_deployment is not None and on_deployment[1] == beta
    monkeypatch.setattr(settings, "self_signup_org", gamma)
    assert await _sign_in(email) is None
