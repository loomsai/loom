"""A host an operator lists for live sources may resolve to a private or loopback address,
never to a link-local, multicast, unspecified or instance-metadata one; the refusal names
no address, and a host nobody listed keeps the refusal every other caller gets."""

from __future__ import annotations

import pytest

from server.core.hosts import vet_host
from server.live.api.models_sources import LiveSourceAddInput
from server.live.app import registrations
from server.settings import settings
from tests.unit._hosts import resolves

_NEVER = "a link-local or metadata address; Loom never reaches it"


async def test_a_listed_private_host_passes_and_is_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    resolves(monkeypatch, lambda host: ["10.0.0.5"])
    assert await vet_host("db.example.com", private_listed=True, name_address=False) == (
        "",
        "10.0.0.5",
    )
    resolves(monkeypatch, lambda host: ["127.0.0.1"])
    assert await vet_host("db.example.com", private_listed=True) == ("", "127.0.0.1")


@pytest.mark.parametrize(
    "address",
    ["169.254.169.254", "fe80::1", "fd00:ec2::254", "100.100.100.200", "::ffff:169.254.1.1"],
)
async def test_link_local_and_metadata_are_never_reached(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    resolves(monkeypatch, lambda host: [address])
    refusal, pinned = await vet_host("db.example.com", private_listed=True, name_address=False)
    assert refusal == f"db.example.com resolves to {_NEVER}" and pinned == ""
    refusal, pinned = await vet_host("db.example.com", name_address=False)
    assert "private or local address" in refusal and pinned == ""
    assert address not in refusal


@pytest.mark.parametrize("address", ["224.0.0.1", "0.0.0.0", "100.64.0.1"])
async def test_a_listed_host_outside_the_private_ranges_is_refused(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    resolves(monkeypatch, lambda host: [address])
    refusal, pinned = await vet_host("db.example.com", private_listed=True, name_address=False)
    assert "private or local address" in refusal and address not in refusal and pinned == ""


async def test_an_unlisted_private_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    resolves(monkeypatch, lambda host: ["10.0.0.5"])
    refusal, pinned = await vet_host("db.example.com", name_address=False)
    assert "private or local address" in refusal and "10.0.0.5" not in refusal and pinned == ""


async def test_every_address_of_a_listed_host_is_vetted(monkeypatch: pytest.MonkeyPatch) -> None:
    resolves(monkeypatch, lambda host: ["10.0.0.5", "169.254.169.254"])
    refusal, _ = await vet_host("db.example.com", private_listed=True)
    assert refusal.endswith(_NEVER)


async def test_registrations_vet_lists_only_the_hosts_the_operator_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolves(monkeypatch, lambda host: ["10.0.0.5"])
    monkeypatch.setattr(settings, "live_private_hosts", "db.example.com")
    assert await registrations.vet("acme", "db.example.com") == ("", "10.0.0.5")
    refusal, _ = await registrations.vet("acme", "other.example.com")
    assert "private or local address" in refusal and "10.0.0.5" not in refusal


async def test_an_added_host_is_vetted_as_the_list_spells_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolves(monkeypatch, lambda host: ["10.0.0.5"])
    monkeypatch.setattr(settings, "live_private_hosts", "db.example.com")
    for sent in ("DB.Example.com", "db.example.com."):
        host = LiveSourceAddInput(org="acme", namespace="team", name="events", host=sent).host
        assert host == "db.example.com"
        assert await registrations.vet("acme", host) == ("", "10.0.0.5")


def test_the_private_host_list_is_validated() -> None:
    from server.settings.catalog import LiveSettings

    assert LiveSettings(live_private_hosts="db.example.com, 10.0.0.5").live_private_host_set() == {
        "db.example.com",
        "10.0.0.5",
    }
    with pytest.raises(ValueError):
        LiveSettings(live_private_hosts="db.example.com:9000")
