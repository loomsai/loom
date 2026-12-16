"""Operator provisioning cannot be substituted by a database approval."""

import ssl
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.knowledge.app import mcp_worker_pg_directory
from server.knowledge.app.mcp_worker_routes import WorkerProfile, WorkerRoute, open_worker_routes
from server.settings import settings

_PROFILE = "3" * 64


def _route() -> WorkerRoute:
    return WorkerRoute(
        worker_id=uuid4(),
        tls_origin="https://worker.example",
        tls=ssl.create_default_context(),
        issuer="loom",
        grant_key=Ed25519PrivateKey.generate(),
        profiles=(WorkerProfile("org", _PROFILE, frozenset({"live"})),),
        max_live_requests=2,
    )


@pytest.mark.asyncio
async def test_database_approval_requires_exact_provisioned_route(monkeypatch) -> None:
    route = _route()
    current = AsyncMock(return_value=17)
    monkeypatch.setattr(mcp_worker_pg_directory.approvals, "current_generation", current)
    async with open_worker_routes((route,)) as routes:
        directory = mcp_worker_pg_directory.live_directory(routes)
        assert directory.worker(route.worker_id) is not None
        assert directory.worker(uuid4()) is None
        assert not await directory.worker_approval(
            "other", "docs", route.worker_id, _PROFILE, "live", False
        )
        assert not await directory.worker_approval(
            "org", "docs", route.worker_id, "f" * 64, "live", False
        )
        assert not await directory.worker_approval(
            "org", "docs", route.worker_id, _PROFILE, "live", True
        )
        assert not await directory.worker_approval(
            "org", "docs", route.worker_id, _PROFILE, "snapshot", False
        )
        current.assert_not_awaited()
        assert (
            await directory.worker_approval("org", "docs", route.worker_id, _PROFILE, "live", False)
            == 17
        )
        current.assert_awaited_once_with("org", "docs", route.worker_id, _PROFILE, "live", False)


@pytest.mark.asyncio
async def test_each_channel_holds_the_copy_concurrency_in_its_sync_share(monkeypatch) -> None:
    monkeypatch.setattr(settings, "knowledge_source_worker_copy_concurrency", 5)
    route = _route()
    async with open_worker_routes((route,)) as routes:
        channel = routes.get(route.worker_id)
        assert channel is not None
        # Only the wiring is checked here; the share's behaviour is in test_mcp_worker_read.
        assert channel._slots["sync"] == 5


@pytest.mark.asyncio
async def test_the_sync_share_holds_every_turn_in_flight_at_once(monkeypatch) -> None:
    # Each worker turn running at once sends up to the copy concurrency on one channel.
    monkeypatch.setattr(settings, "knowledge_source_worker_copy_concurrency", 3)
    monkeypatch.setattr(settings, "knowledge_source_worker_turn_concurrency", 4)
    route = _route()
    async with open_worker_routes((route,)) as routes:
        channel = routes.get(route.worker_id)
        assert channel is not None
        assert channel._slots["sync"] == 12


@pytest.mark.asyncio
async def test_routes_reject_duplicate_workers_and_insecure_credentials() -> None:
    route = _route()
    with pytest.raises(ValueError, match="duplicate source worker id"):
        async with open_worker_routes((route, route)):
            pytest.fail("duplicate workers opened")
    # An insecure route opens no channel; a wildcard profile cannot be built at all.
    with pytest.raises(ValueError, match="TLS verification is required"):
        async with open_worker_routes((replace(route, tls=ssl._create_unverified_context()),)):
            pytest.fail("an unverified worker channel opened")
    with pytest.raises(ValueError, match="invalid source worker profile"):
        WorkerProfile("*", _PROFILE, frozenset({"live"}))


def test_a_route_refuses_its_grant_key_as_the_enrollment_verifier() -> None:
    route = _route()
    with pytest.raises(ValueError, match="invalid source worker route"):
        replace(route, enrollment_verifier=route.grant_key.public_key())


@pytest.mark.asyncio
async def test_enrollment_keys_require_the_exact_provision_and_a_current_generation() -> None:
    route = replace(_route(), enrollment_verifier=Ed25519PrivateKey.generate().public_key())
    async with open_worker_routes((route,)) as routes:
        assert routes.enrollment_route(route.worker_id, "other", "docs", _PROFILE, 1) is None
        assert routes.enrollment_route(route.worker_id, "org", "docs", "9" * 64, 1) is None
        assert routes.enrollment_route(route.worker_id, "org", "docs", _PROFILE, 0) is None
        assert routes.enrollment_route(uuid4(), "org", "docs", _PROFILE, 17) is None
        binding = routes.enrollment_route(route.worker_id, "org", "docs", _PROFILE, 17)
        assert binding is not None
        assert binding.approval_namespace == "docs" and binding.approval_generation == 17
        assert binding.worker_key is route.enrollment_verifier
        assert binding.grant_key is route.grant_key
        assert binding.channel is routes.get(route.worker_id)
    async with open_worker_routes((replace(route, enrollment_verifier=None),)) as routes:
        assert routes.enrollment_route(route.worker_id, "org", "docs", _PROFILE, 17) is None


def test_a_route_bounds_its_grant_issuer() -> None:
    route = _route()
    assert replace(route, issuer="i" * 255).issuer == "i" * 255
    for issuer in ("", "i" * 256, "é"):
        with pytest.raises(ValueError, match="invalid source worker route"):
            replace(route, issuer=issuer)
