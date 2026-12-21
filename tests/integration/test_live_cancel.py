# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A ClickHouse statement still running at its call's deadline is killed on the target by
its query id, against a real user on the test's own server, through the real HTTP router
in this process: the call is cut off at the deadline, and the target's query log holds
the kill and the run it cancelled. From 26.10 a user kills its own statements with no
grant, so the kill's answer confirms the stop; an earlier server refuses the kill to a
user with no grant on `system.processes`, and the stop reads unconfirmed."""

from __future__ import annotations

import time
from typing import Any

import pytest

from server.live.app.engines import clickhouse
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration.test_live_registration_ready import _approved, _registered, _spec

pytestmark = [
    pytest.mark.oldest_clickhouse,
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

# Numbers, each after a pause; the user reads one row a block, so a kill stops the
# statement at the next row.
_SLOW = {
    "id": "slow",
    "title": "Numbers, slowly",
    "description": "Numbers, each after a pause.",
    "sql": "SELECT number, sleepEachRow({pause:Float64}) AS slept FROM numbers(20)",
    "params": [{"name": "pause", "type": "float", "required": True, "min": 0, "max": 1}],
    "columns": [{"name": "number", "type": "UInt64"}, {"name": "slept", "type": "UInt8"}],
    "golden_params": {"pause": 0.0},
}


def _statements(targets: LiveTargets, request_id: str) -> dict[str, int]:
    """The exception code of each statement of the request that ended on the target, by
    its part (`estimate`, `run`, `kill`)."""
    targets.ch.command("SYSTEM FLUSH LOGS query_log")
    rows = targets.ch.query(
        "SELECT query_id, exception_code FROM system.query_log "
        "WHERE query_id LIKE {prefix:String} AND type != 'QueryStart'",
        parameters={"prefix": f"loom\\_{request_id}\\_%"},
    )
    return {qid.rsplit("_", 1)[1]: code for qid, code in rows.result_rows}


def _kills_own_statements(version: str) -> bool:
    major, minor = (int(p) for p in version.split(".")[:2])
    return (major, minor) >= (26, 10)


async def test_a_statement_past_its_deadline_is_killed_on_the_target(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancels: list[bool] = []
    monkeypatch.setattr(
        clickhouse.metrics, "record_live_cancel", lambda *, confirmed: cancels.append(confirmed)
    )
    org, admin, user = await _registered(served, mint_test_token, live_targets, "readonly_one")
    raw = _spec(live_targets)
    raw["operations"].append(_SLOW)
    _, approved = await _approved(served, admin, org, raw)
    assert approved.status_code == 200, approved.text[:800]
    login = user["login"]
    live_targets.ch.command(f"ALTER USER {login} SETTINGS PROFILE '{login}_p', max_block_size = 1")
    viewer = token(mint_test_token, org, "analytics", "viewer")
    began = time.monotonic()
    # The call's statement stops about 0.7 s in, before the 1 s the source's own time
    # limit allows it.
    answered = await post(
        served,
        viewer,
        "live.query",
        {
            "org": org,
            "calls": [{"op": "analytics/events/slow", "params": {"pause": 0.1}}],
            "deadline_ms": 1500,
        },
    )
    assert answered.status_code == 200, answered.text[:800]
    assert time.monotonic() - began < 2.5
    out = answered.json()
    [call] = out["calls"]
    assert (call["status"], call["reason"], call.get("rows")) == ("cut_off", "deadline", None)
    assert call["stats"]["rows_read"] is None
    sent = _statements(live_targets, out["request_id"])
    assert set(sent) == {"estimate", "run", "kill"}
    if _kills_own_statements(live_targets.version):
        assert call["stats"]["cancel_confirmed"] is True
        assert sent == {"estimate": 0, "run": 394, "kill": 0}
        assert cancels == [True]
    else:
        assert call["stats"]["cancel_confirmed"] is False
        assert sent["kill"] == 497
        assert cancels == [False]
