"""GET /v1/whoami — service-account self-introspection."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import jwt as pyjwt
import pytest

from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


@pytest.mark.asyncio
async def test_whoami_unauthenticated(control_plane_url: str) -> None:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=5.0) as c:
        r = await c.get("/v1/whoami")
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is False


@pytest.mark.asyncio
async def test_whoami_with_valid_token(control_plane_url: str) -> None:
    from server.auth.jwt import mint_token

    # mint_token defaults to ttl_seconds=None (indefinite — no exp
    # claim). This test wants an exp to assert on, so opt in explicitly.
    token = mint_token(
        subject="sa-test",
        org="clickhouse",
        namespaces=["eng-tooling"],
        roles=["VIEWER", "WRITER"],
        ttl_seconds=3600,
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=5.0,
        headers={"Authorization": f"Bearer {token}"},
    ) as c:
        r = await c.get("/v1/whoami")
    body = r.json()
    assert body["authenticated"] is True
    assert body["subject"] == "sa-test"
    assert body["org"] == "clickhouse"
    assert body["namespaces"] == ["eng-tooling"]
    assert set(body["roles"]) == {"VIEWER", "WRITER"}
    assert body["is_service_account"] is True
    # the signing kid: `default` (the root secret) unless a keyring key signs
    assert body["kid"] == pyjwt.get_unverified_header(token)["kid"]
    assert body["exp"] > 0


@pytest.mark.asyncio
async def test_whoami_rejects_invalid_token(control_plane_url: str) -> None:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=5.0,
        headers={"Authorization": "Bearer not-a-real-jwt-at-all"},
    ) as c:
        r = await c.get("/v1/whoami")
    # whoami intentionally returns 200 + authenticated=false on bad tokens
    # so the SPA can drop the stale token and show the login surface
    # without bouncing into an error state.
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is False
    assert body.get("reason")


@pytest.mark.asyncio
async def test_whoami_surfaces_kid_during_rotation(control_plane_url: str) -> None:
    """A token's signing kid is reported back."""
    from server.auth.jwt import mint_token

    token = mint_token(
        subject="sa-kid-test",
        org="clickhouse",
        namespaces=["t"],
        roles=["VIEWER"],
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=5.0,
        headers={"Authorization": f"Bearer {token}"},
    ) as c:
        body = (await c.get("/v1/whoami")).json()
    assert body["kid"] == pyjwt.get_unverified_header(token)["kid"]


@pytest.mark.asyncio
async def test_whoami_reports_a_pinned_session_scope(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    token = mint_test_token(
        org=unique_org("whoami"),
        namespaces=["test"],
        roles=["viewer"],
        read_scope="own_session",
        read_user_id="pinned",
    )
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=5.0) as c:
        response = await c.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    body = response.json()
    assert body["read_scope"] == "own_session"
    assert body["read_user_pinned"] is True
    assert "read_user_id" not in body


async def _whoami_acting_for(base_url: str, token: str, acting_for: str) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": acting_for}
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as c:
        response = await c.get("/v1/whoami", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_whoami_from_a_bearer_that_is_not_trusted_reports_no_impersonator(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    token = mint_test_token(org=unique_org("whoami"), namespaces=["test"], roles=["viewer"])
    body = await _whoami_acting_for(control_plane_url, token, "person@example.com")
    assert body["effective_subject"] == body["subject"] == "test-suite"
    assert body["impersonated_by"] == ""


@pytest.mark.asyncio
async def test_whoami_from_a_trusted_caller_reports_the_person_it_acts_for(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """`gateway` is the caller the development server and CI's integration jobs trust
    (LOOM_TRUSTED_CALLERS)."""
    token = mint_test_token(
        org=unique_org("whoami"), namespaces=["test"], roles=["viewer"], subject="gateway"
    )
    body = await _whoami_acting_for(control_plane_url, token, "person@example.com")
    if body["effective_subject"] == body["subject"]:
        pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    assert (body["subject"], body["effective_subject"], body["impersonated_by"]) == (
        "gateway",
        "person@example.com",
        "gateway",
    )
