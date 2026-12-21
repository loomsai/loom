# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The outbound hosts a live source's approval lists, on the test's own ClickHouse through
the real HTTP router in this process: `live.source.set_spec` answers the source's host
until its spec is approved, a process that did not approve it lists the host once it reads
the approved hosts from the store, and under `enforce` the source's check then reaches its
host for its org alone."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration import _live_targets
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    live_targets,
    post,
    served,
    store,
)
from tests.integration._resources import unique_org
from tests.integration.test_live_registration_ready import _registered, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)


def _mode(monkeypatch: pytest.MonkeyPatch, mode: str, allowlist: str) -> None:
    from server.core import hosts
    from server.settings import settings

    monkeypatch.setattr(settings, "outbound_hosts_mode", mode)
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", allowlist)
    hosts._allow_cache.clear()


async def test_an_approved_host_is_listed_for_its_org_on_every_process(
    served: Any,
    store: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import hosts
    from server.core.ch import own_write_reads
    from server.live.app import egress_hosts, registrations

    host = _live_targets.host()
    # The target listens on loopback, which the check never refuses: here it reads as remote,
    # and as no endpoint setting's host (an extractor on loopback would list it).
    loopback = hosts.is_loopback_host
    monkeypatch.setattr(hosts, "is_loopback_host", lambda h: h != host and loopback(h))
    monkeypatch.setattr(hosts, "configured_hosts", lambda: frozenset())
    monkeypatch.setattr(hosts, "_observers", [])
    monkeypatch.setattr(hosts, "_approved", {})
    _mode(monkeypatch, "report", "")
    try:
        org, admin, _ = await _registered(served, mint_test_token, live_targets, "readonly_one")
        where = {"org": org, "namespace": "analytics", "name": "events"}
        set_ = await post(
            served, admin, "live.source.set_spec", {**where, "spec": _spec(live_targets)}
        )
        assert set_.status_code == 200, set_.text[:800]
        assert set_.json()["hosts_added"] == [host]
        approved = await post(
            served, admin, "live.source.approve", {**where, "digest": set_.json()["digest"]}
        )
        assert approved.status_code == 200, approved.text[:800]
        assert approved.json()["check_state"] == "ready"

        # Another process, which read the store before the approval and not since:
        # enforce refuses the host.
        hosts.set_approved_hosts({})
        monkeypatch.setattr(egress_hosts, "_read", True)
        _mode(monkeypatch, "enforce", "api.example.com")
        checked = await post(served, admin, "live.source.check", where)
        assert checked.status_code == 200, checked.text[:800]
        assert checked.json()["check_state"] == "refused"
        [item] = [c for c in checked.json()["checks"] if not c["ok"]]
        assert item["code"] == "host"
        assert "loom settings set outbound_hosts_allowlist" in item["sentence"]

        # Its next read lists the host for this org's live calls, and for no other.
        with own_write_reads():
            await egress_hosts.refresh()
        checked = await post(served, admin, "live.source.check", where)
        assert checked.status_code == 200, checked.text[:800]
        assert checked.json()["check_state"] == "ready"
        refusal, _ = await registrations.vet(unique_org("live-egress-other"), host)
        assert refusal.startswith(f"{host} is not on the outbound host allowlist")
        assert (await hosts.vet_host(host, private_listed=True))[0].startswith(host)

        # Under report the spec answer lists what an approval would add: nothing now.
        _mode(monkeypatch, "report", "api.example.com")
        again = await post(
            served, admin, "live.source.set_spec", {**where, "spec": _spec(live_targets)}
        )
        assert again.status_code == 200, again.text[:800]
        assert (again.json()["state"], again.json()["hosts_added"]) == ("unchanged", [])
    finally:
        hosts._allow_cache.clear()
