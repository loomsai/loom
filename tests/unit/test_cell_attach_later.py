"""`loom cell attach` of a later cell (server/cli/cell_attach.py, `Run.attach_later`) on
fakes: the store refusals a later cell passes and the ones it keeps, and the order of its
steps: its pair's orgs placed, then the tenancy rows of its configured orgs, then serving.
The router's side is tests/unit/test_router_attach.py. CH-free."""

from __future__ import annotations

import argparse
from typing import Any

import httpx
import pytest

from server.cli import cell_attach, cell_control
from server.cli import cell_attach_pg as apg
from server.core import cell
from server.core.cell_ch import Refusal, Refused
from tests.unit.cell_control_owner import owner as _owner

FIELDS = {
    **cell.DEFAULTS,
    "deployment_id": "dep-2",
    "configured_orgs": ["jit-org", "code-org"],
    # What the build before this one listed; this one places none of it.
    "end_user_orgs": ["partner", "tenant-*", "jit-org"],
}
CURRENT = cell.as_value(FIELDS)
NEXT = cell.as_value({**FIELDS, "configured_orgs": ["jit-org", "code-org", "tracker-org"]})


def _args(**over: Any) -> argparse.Namespace:
    fields: dict[str, Any] = {
        "cell": "second",
        "wait": 10,
        "scan_budget": 100,
        "dry_run": False,
        "ch_allow_user": [],
        "ch_allow_user_directory": [],
        "ch_allow_object": [],
        "ch_allow_replica": [],
        "pg_allow_role": [],
        "router": "http://127.0.0.1:7900",
    }
    return argparse.Namespace(**{**fields, **over})


class _Conn:
    async def fetchval(self, sql: str, *_a: Any) -> Any:
        assert "FROM loom.authority" in sql
        return "dep-2"


def _run(row: dict[str, Any]) -> cell_attach.Run:
    router = cell_attach.Router(httpx.URL("http://127.0.0.1:7900"), "second", None)
    run = cell_attach.Run(None, _args(), router, lambda _t: None)
    run.row = row
    run.lock_conn = _Conn()
    run.own_fp = (CURRENT, NEXT)
    return run


_LATER = {
    "cell": "second",
    "is_first": False,
    "state": "attaching",
    "deployment_id": "dep-2",
    "host": "second.example",
    "other": "first",
}


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What the store refusals read: the ClickHouse authority, the cell's mode and first
    row, and the deployment id the cell's host answers."""
    from server.core import pg_profile

    read: dict[str, Any] = {
        "mode": "enforced",
        "first": (False, "second"),
        "health": "dep-2",
        "asked": [],
    }

    async def recorded(_ch: Any) -> dict[str, Any]:
        return {"deployment_id": "dep-2"}

    async def read_mode(_conn: Any) -> tuple[str, Any]:
        return read["mode"], read["first"]

    async def health(_self: Any, host: str) -> str:
        read["asked"].append(host)
        return read["health"]

    monkeypatch.setattr(pg_profile, "recorded_authority", recorded)
    monkeypatch.setattr(apg, "read_mode", read_mode)
    monkeypatch.setattr(cell_attach.Router, "health", health)
    return read


@pytest.mark.asyncio
async def test_a_later_cell_passes_the_store_refusals_beside_the_first(
    stores: dict[str, Any],
) -> None:
    """Another row is the first cell, which a later cell attaches beside; its own host is
    asked for the deployment id."""
    run = _run(dict(_LATER))
    assert await run.stores_refusals() == []
    assert stores["asked"] == ["second.example"]


@pytest.mark.asyncio
async def test_a_later_cell_keeps_the_host_and_first_row_checks(stores: dict[str, Any]) -> None:
    stores.update(health="dep-other", first=(True, "second"))
    refusals = await _run(dict(_LATER)).stores_refusals()
    assert [str(r) for r in refusals] == [
        "postgres loom.cell_first: reads (True, 'second'), not (false, second)",
        "https://second.example/v1/health/deployment: answers deployment id 'dep-other', "
        "not 'dep-2'",
    ]


@pytest.mark.asyncio
async def test_a_later_cell_refuses_a_recording_mode_row_before_writing(
    stores: dict[str, Any],
) -> None:
    """A later cell's attach has no mode commit, so a `recording` row (a hand edit or a
    partial restore) refuses before any placement, which would stop every rerun."""
    stores["mode"] = "recording"
    reasons = [str(r) for r in await _run(dict(_LATER)).stores_refusals()]
    assert reasons == ["postgres cell state: reads recording, not enforced"]


@pytest.mark.asyncio
async def test_the_first_cell_still_refuses_another_row(stores: dict[str, Any]) -> None:
    stores.update(first=(True, "first"), mode="recording")
    run = _run({**_LATER, "cell": "first", "is_first": True, "other": "second"})
    run.name = "first"
    reasons = [r.reason for r in await run.stores_refusals()]
    assert reasons == ["another cell, second, is registered: remove it first (loom cell remove)"]


@pytest.mark.asyncio
async def test_any_cell_refuses_a_serving_row(stores: dict[str, Any]) -> None:
    reasons = [r.reason for r in await _run({**_LATER, "state": "serving"}).stores_refusals()]
    assert reasons == ["is serving: attach runs while attaching"]


class _Steps:
    """The calls a later attach makes, in order, with the router's answers."""

    def __init__(self, run: cell_attach.Run, refuse: str = "") -> None:
        self.calls: list[Any] = []
        self.refuse = refuse
        run.owner = _owner(None)
        run.begun_keys_fp = run.keys_fp = "k"

    def patch(self, monkeypatch: pytest.MonkeyPatch, run: cell_attach.Run) -> None:
        async def claim(_conn: Any, _call: Any, row: dict[str, Any]) -> dict[str, Any]:
            self.calls.append("claim")
            return row

        async def step(name: str) -> None:
            self.calls.append(name)

        async def mutate(path: str, body: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((path, body.get("orgs")))
            if path == "/attach/place" and self.refuse:
                raise Refused([Refusal("router", self.refuse)])
            if path == "/attach/serving":
                return {"state": "serving", "placed_orgs": 4}
            return {"placed": len(body["orgs"])}

        async def write_tenancy(_owner: Any, orgs: Any) -> int:
            self.calls.append(("tenancy", sorted(orgs)))
            return len(orgs)

        async def cheap_checks(_stopped_unset: str) -> None:
            self.calls.append("checks")

        monkeypatch.setattr(cell_control, "claim", claim)
        monkeypatch.setattr(apg, "write_tenancy", write_tenancy)
        monkeypatch.setattr(run, "begin", lambda: step("begin"))
        monkeypatch.setattr(run, "triggers", lambda: step("triggers"))
        monkeypatch.setattr(run, "mutate", mutate)
        monkeypatch.setattr(run, "cheap_checks", cheap_checks)
        monkeypatch.setattr(run, "last_reads", lambda: step("last reads"))
        monkeypatch.setattr(run, "confirm_lock", lambda: step("lock"))

        async def serving() -> dict[str, Any]:
            return await mutate("/attach/serving", {})

        monkeypatch.setattr(run, "serving", serving)


@pytest.mark.asyncio
async def test_a_later_cell_places_its_pair_then_holds_its_configured_orgs_then_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both values' configured orgs go to the router, and no end-user org: an end-user
    org is placed at its first sign-in. The tenancy rows follow the placements."""
    run = _run(dict(_LATER))
    steps = _Steps(run)
    steps.patch(monkeypatch, run)
    assert await run.attach_later() == 0
    configured = ["code-org", "jit-org", "tracker-org"]
    assert steps.calls == [
        "claim",
        "begin",
        "triggers",
        "lock",
        ("/attach/place", configured),
        ("tenancy", configured),
        "checks",
        "last reads",
        ("/attach/serving", None),
    ]
    assert run.report["tenancy_rows_written"] == 3 and run.report["state"] == "serving"


@pytest.mark.asyncio
async def test_a_refused_batch_leaves_no_org_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured org placed on another cell refuses the batch: no tenancy row makes this
    cell serve an org another cell holds."""
    run = _run(dict(_LATER))
    steps = _Steps(run, refuse="org 'jit-org' is placed in cell 'first'")
    steps.patch(monkeypatch, run)
    with pytest.raises(Refused, match="placed in cell 'first'"):
        await run.attach_later()
    assert not any(isinstance(c, tuple) and c[0] == "tenancy" for c in steps.calls)


@pytest.mark.asyncio
async def test_a_root_secret_change_during_a_later_attach_refuses_before_serving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(dict(_LATER))
    steps = _Steps(run)
    steps.patch(monkeypatch, run)

    async def rotated(_stopped_unset: str) -> None:
        run.keys_fp = "rotated"

    monkeypatch.setattr(run, "cheap_checks", rotated)
    with pytest.raises(Refused, match="a root-secret rotation"):
        await run.attach_later()
    assert ("/attach/serving", None) not in steps.calls


@pytest.mark.asyncio
async def test_a_later_dry_run_names_the_orgs_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(dict(_LATER))
    run.args.dry_run = True
    steps = _Steps(run)
    steps.patch(monkeypatch, run)
    assert await run.attach_later() == 0
    assert steps.calls == []
    assert run.report["configured_orgs"] == ["code-org", "jit-org", "tracker-org"]
    assert "end_user_orgs" not in run.report


@pytest.mark.asyncio
async def test_a_later_row_takes_the_later_path_through_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the refusals, a later row goes to `attach_later`: no scan and no
    `attach/enforced`, which the first cell's path sends."""
    run = _run(dict(_LATER))
    calls: list[str] = []

    async def step(name: str, answer: Any = None) -> Any:
        calls.append(name)
        return answer

    monkeypatch.setattr(run, "read_own_row", lambda: step("read own row"))
    monkeypatch.setattr(run, "refusals", lambda: step("refusals", (None, set(), [])))
    monkeypatch.setattr(run, "attach_later", lambda: step("attach later", 0))
    monkeypatch.setattr(run, "scan", lambda *_a: step("scan"))
    monkeypatch.setattr(run, "mutate", lambda path, _body: step(path))
    monkeypatch.setattr(cell_control, "claim", lambda *_a: step("claim"))
    assert await run._owned(_owner(None)) == 0
    assert calls == ["read own row", "refusals", "attach later"]
