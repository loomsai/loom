"""One org may have at most its share of LOOM_TENANT_MAX_CONCURRENT_REQUESTS
running in a process, never fewer than LOOM_TENANT_MIN_IN_FLIGHT_PER_PROCESS, and
at most its share of LOOM_TENANT_MAX_CONCURRENT_HELD held calls: a slot is
released however the call ends, and a held call takes no request slot. An org's own
request cap (a `tenant.inflight` runtime override) replaces the formula on every
process."""

from __future__ import annotations

import asyncio
import logging
from contextlib import ExitStack
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import boot
from server.auth.jwt import AuthInfo
from server.core import admission, org_quota, pg, ratelimit, settings_overrides, tenant_slots
from server.core import runtime_overrides as ro
from server.core.errors import RateLimitedError
from server.insights.app.admin_routes import admin_router
from server.observability import budgets
from server.operations.base import Role
from server.settings import settings
from server.tasks.api.ops_task import OPERATIONS as TASK_OPERATIONS
from server.transport import gates

_TARGET = gates.Target(org="acme", namespace="n", named_namespace="n", register_namespace="n")
_PULL = next(op for op in TASK_OPERATIONS if op.name == "task.pull")


def _auth(org: str = "acme") -> AuthInfo:
    return AuthInfo(
        subject="alice", org=org, namespaces=("n",), roles=(Role.VIEWER,), is_service_account=False
    )


def _processes(monkeypatch: pytest.MonkeyPatch, replicas: int, workers: int) -> None:
    monkeypatch.setattr(settings, "replica_count", replicas)
    monkeypatch.setattr(settings, "web_workers", workers)


@pytest.fixture(autouse=True)
def _one_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 2)
    monkeypatch.setattr(settings, "tenant_min_in_flight_per_process", 1)
    monkeypatch.setattr(settings, "tenant_max_concurrent_held", 256)
    _processes(monkeypatch, 1, 1)
    monkeypatch.setattr(tenant_slots, "_IN_FLIGHT", {})
    monkeypatch.setattr(tenant_slots, "_HELD", {})


def test_admits_the_cap_and_refuses_one_more() -> None:
    with gates.tenant_slot(_auth(), _TARGET), gates.tenant_slot(_auth(), _TARGET):
        with pytest.raises(RateLimitedError) as caught:
            with gates.tenant_slot(_auth(), _TARGET):
                pass
        assert caught.value.status_code == 429 and caught.value.code == "RATE_LIMITED"
        assert caught.value.extra["retry_after_s"] == 1
        # another org has its own slots
        with gates.tenant_slot(_auth("other"), _TARGET):
            pass
    assert tenant_slots._IN_FLIGHT == {}


def test_a_failing_handler_releases_its_slot() -> None:
    for _ in range(3):
        with pytest.raises(ValueError), gates.tenant_slot(_auth(), _TARGET):
            raise ValueError("handler failed")
    assert tenant_slots._IN_FLIGHT == {}


def test_the_org_is_the_tokens_not_the_requests() -> None:
    foreign = gates.Target(org="victim", namespace="n", named_namespace="n", register_namespace="n")
    with gates.tenant_slot(_auth(), foreign):
        assert tenant_slots._IN_FLIGHT == {"acme": 1}


def test_the_request_cap_keeps_mains_figure_on_one_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    """256, 64 and 32 per org at 1, 4 and 8 web workers, as before the floor."""
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 256)
    monkeypatch.setattr(settings, "tenant_min_in_flight_per_process", 16)
    for workers, cap in ((1, 256), (4, 64), (8, 32)):
        _processes(monkeypatch, 1, workers)
        assert tenant_slots.inflight_cap("acme") == cap
    _processes(monkeypatch, 2, 8)
    assert tenant_slots.inflight_cap("acme") == 16


def test_at_320_processes_an_org_keeps_16_requests_per_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """main gave max(1, 256 // 320) = 1: an org's second concurrent request on a process
    got 429. The floor admits 16, and the 17th is refused."""
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 256)
    monkeypatch.setattr(settings, "tenant_min_in_flight_per_process", 16)
    _processes(monkeypatch, 40, 8)
    assert tenant_slots.inflight_cap("acme") == 16
    with ExitStack() as running:
        for _ in range(16):
            running.enter_context(gates.tenant_slot(_auth(), _TARGET))
        with pytest.raises(RateLimitedError), gates.tenant_slot(_auth(), _TARGET):
            pass
    assert tenant_slots._IN_FLIGHT == {}


def test_zero_turns_the_cap_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 0)
    assert tenant_slots.inflight_cap("acme") == 0
    with gates.tenant_slot(_auth(), _TARGET), gates.tenant_slot(_auth(), _TARGET):
        with gates.tenant_slot(_auth(), _TARGET):
            pass
    assert tenant_slots._IN_FLIGHT == {}


def test_the_held_cap_is_divided_with_no_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    for (replicas, workers), cap in (((1, 1), 256), ((1, 4), 64), ((1, 8), 32), ((40, 8), 1)):
        _processes(monkeypatch, replicas, workers)
        assert tenant_slots.held_cap() == cap
    monkeypatch.setattr(settings, "tenant_max_concurrent_held", 0)
    assert tenant_slots.held_cap() == 0


def test_a_long_poll_moves_to_the_held_counts_and_frees_its_request_slot() -> None:
    """16 of an org's task.pull calls waiting on one process leave its request cap whole."""
    payload = _PULL.input_model.model_validate(
        {"org": "acme", "namespace": "n", "inbox": "i", "wait_seconds": 30}
    )
    adm = admission.Admission()
    with admission.admitted(adm):
        adm.take(admission.REQUESTS)
        with gates.tenant_slot(_auth(), None):
            tenant_slots.hold_long_poll(_PULL, payload)
            assert adm.slot == admission.HELD
            assert tenant_slots._HELD == {"acme": 1} and tenant_slots._IN_FLIGHT == {}
            # The org's request cap (2) is whole for its other ops.
            with gates.tenant_slot(_auth(), _TARGET), gates.tenant_slot(_auth(), _TARGET):
                pass
    assert tenant_slots._HELD == {} and tenant_slots._IN_FLIGHT == {}


def test_a_long_poll_past_the_held_cap_waits_as_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """At 4 web workers the cap is 64: the org's 65th long-poll is not refused, it stays in
    the request pools, and another org's long-poll still moves."""
    _processes(monkeypatch, 1, 4)
    monkeypatch.setitem(tenant_slots._HELD, "acme", 64)
    payload = _PULL.input_model.model_validate(
        {"org": "acme", "namespace": "n", "inbox": "i", "wait_seconds": 30}
    )
    for org, moves in (("acme", False), ("other", True)):
        adm = admission.Admission()
        with admission.admitted(adm):
            adm.take(admission.REQUESTS)
            with gates.tenant_slot(_auth(org), None):
                tenant_slots.hold_long_poll(_PULL, payload)
                assert adm.slot == (admission.HELD if moves else admission.REQUESTS)
    assert tenant_slots._HELD == {"acme": 64}


def test_a_stream_past_the_held_cap_gets_429_and_closing_frees_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _processes(monkeypatch, 1, 4)  # cap 64
    monkeypatch.setitem(tenant_slots._HELD, "acme", 63)
    first = admission.Admission()
    with admission.admitted(first):
        first.take(admission.HELD)
        tenant_slots.hold_until_answered("acme")
        assert tenant_slots._HELD["acme"] == 64
        second = admission.Admission()
        with admission.admitted(second):
            second.take(admission.HELD)
            with pytest.raises(RateLimitedError):
                tenant_slots.hold_until_answered("acme")
            tenant_slots.hold_until_answered("other")  # another org's own share
    # The answers have been sent: their slots are back.
    assert tenant_slots._HELD == {"acme": 63}


def test_an_answer_in_flight_holds_a_held_slot_and_no_request_slot() -> None:
    """The assistant's answer arrives on a held process slot, so its org slot is a held one."""
    adm = admission.Admission()
    with admission.admitted(adm):
        adm.take(admission.HELD)
        with tenant_slots.hold("acme"):
            assert tenant_slots._HELD == {"acme": 1} and tenant_slots._IN_FLIGHT == {}
    assert tenant_slots._HELD == {}


def test_a_sleeping_refusal_moves_both_slots_and_back() -> None:
    adm = admission.Admission()
    with admission.admitted(adm), gates.tenant_slot(_auth(), None):
        adm.take(admission.REQUESTS)
        assert tenant_slots.to_held()
        assert tenant_slots._HELD == {"acme": 1} and tenant_slots._IN_FLIGHT == {}
        tenant_slots.to_request()
        assert tenant_slots._IN_FLIGHT == {"acme": 1} and tenant_slots._HELD == {}


def test_with_no_request_cap_a_long_poll_still_counts_against_the_held_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 0)
    _processes(monkeypatch, 1, 4)  # held cap 64
    monkeypatch.setitem(tenant_slots._HELD, "acme", 64)
    payload = _PULL.input_model.model_validate(
        {"org": "acme", "namespace": "n", "inbox": "i", "wait_seconds": 30}
    )
    for org, moves in (("acme", False), ("other", True)):
        adm = admission.Admission()
        with admission.admitted(adm):
            adm.take(admission.REQUESTS)
            with gates.tenant_slot(_auth(org), None):
                tenant_slots.hold_long_poll(_PULL, payload)
                assert adm.slot == (admission.HELD if moves else admission.REQUESTS)
                if moves:
                    assert tenant_slots._HELD["other"] == 1
                    tenant_slots.to_request()  # back to no request count at all
                    assert tenant_slots._IN_FLIGHT == {} and "other" not in tenant_slots._HELD
    assert tenant_slots._HELD == {"acme": 64} and tenant_slots._IN_FLIGHT == {}


class _OverridesTable:
    """loom.runtime_overrides, counting every statement sent to it."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.statements = 0
        self.clock = 10**18

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        self.statements += 1
        self.clock += 1
        return {"v": self.clock}

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.statements += 1
        for r in rows:
            self.rows[(r["kind"], r["key"])] = r

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.statements += 1
        return list(self.rows.values())


def _another_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forget what this process holds of the overrides, as a process that did not
    serve the admin call."""
    monkeypatch.setattr(ro, "_own", {})
    monkeypatch.setattr(tenant_slots, "_inflight_overrides", {})


def test_an_override_caps_a_claim_only_org_on_every_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse-only: an org that exists only as a token claim gets its own request cap
    through /v1/admin/tenant_inflight.set. Another process adopts it on its next refresh,
    the org's third request there gets 429 with no statement sent, its held cap does not
    move, and a clear restores the formula's cap."""
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 256)
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(pg, "enabled", lambda: False)
    # The other overrides the boot step adopts: put back when the test ends.
    monkeypatch.setattr(settings_overrides, "_adopted", False)
    monkeypatch.setattr(org_quota, "_limits", {})
    monkeypatch.setattr(ratelimit, "_limiter", ratelimit.Limiter())
    monkeypatch.setattr(budgets, "_overrides", budgets.BudgetOverrides())
    table = _OverridesTable()
    monkeypatch.setattr(ro, "_default_client", lambda: table)
    _another_process(monkeypatch)
    app = FastAPI()
    app.include_router(admin_router)
    client = TestClient(app)

    r = client.post("/v1/admin/tenant_inflight.set", json={"org": "claimed", "per_process": 2})
    assert r.status_code == 200
    assert r.json() == {
        "ok": True,
        "org": "claimed",
        "per_process": 2,
        "previous": None,
        "applied": 2,
    }
    _another_process(monkeypatch)
    asyncio.run(boot.adopt_runtime_overrides())
    assert tenant_slots.inflight_cap("claimed") == 2
    assert tenant_slots.inflight_cap("other") == 256
    held = tenant_slots.held_cap()

    before = table.statements
    with tenant_slots.hold("claimed"), tenant_slots.hold("claimed"):
        with pytest.raises(RateLimitedError), tenant_slots.hold("claimed"):
            pass
        with tenant_slots.hold("other"):
            pass
    assert table.statements == before
    assert tenant_slots.held_cap() == held

    r = client.post("/v1/admin/tenant_inflight.set", json={"org": "claimed", "clear": True})
    assert r.status_code == 200 and r.json()["previous"] == 2 and r.json()["per_process"] is None
    assert r.json()["applied"] == 256  # the formula's share again
    _another_process(monkeypatch)
    asyncio.run(boot.adopt_runtime_overrides())
    assert tenant_slots.inflight_cap("claimed") == 256
    assert tenant_slots._IN_FLIGHT == {}


def test_an_override_sets_the_cap_where_the_formula_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With tenant_max_concurrent_requests 0 no org is capped, but an org with its own cap
    is held to it."""
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 0)
    monkeypatch.setattr(tenant_slots, "_inflight_overrides", {})
    tenant_slots.adopt({ro.TENANT_INFLIGHT: {("acme",): {"per_process": 1}}})
    assert tenant_slots.inflight_cap("acme") == 1 and tenant_slots.inflight_cap("other") == 0
    with tenant_slots.hold("acme"):
        with pytest.raises(RateLimitedError), tenant_slots.hold("acme"):
            pass
    assert tenant_slots._IN_FLIGHT == {}


def test_an_unusable_override_is_skipped_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(tenant_slots, "_inflight_overrides", {})
    monkeypatch.setattr(tenant_slots, "_unusable", set())
    snapshot: ro.Snapshot = {
        ro.TENANT_INFLIGHT: {
            ("good",): {"per_process": 3},
            ("zero",): {"per_process": 0},
            ("float",): {"per_process": 2.5},
            ("text",): "3",
            ("two", "parts"): {"per_process": 3},
        }
    }
    with caplog.at_level(logging.WARNING, logger="loom.tenant_slots"):
        tenant_slots.adopt(snapshot)
        tenant_slots.adopt(snapshot)
    assert tenant_slots._inflight_overrides == {"good": 3}
    assert len(caplog.records) == 4
