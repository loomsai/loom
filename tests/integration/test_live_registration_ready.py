# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A live source becomes ready once a namespace admin approves its spec, against real
ClickHouse users on the test's own server, through the real HTTP router in this process:
each operation's golden parameters must return its declared columns, a wrong column type
is refused and keeps the approved spec, a viewer's list shows the operations and no
connection detail, and the target's query log tags each golden statement with its item."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    head,
    live_targets,
    post,
    readonly_one,
    readonly_two,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

ROOT = Path(__file__).resolve().parents[2]
_OPS = ["errors_by_service", "event", "recent", "search_events"]


def _errors(targets: LiveTargets) -> None:
    """The run database's error events and the parameterized view the spec names."""
    db = targets.database
    targets.ch.command(
        f"CREATE TABLE {db}.errors (id UInt64, ts DateTime64(3, 'UTC'), service String, "
        "level String, message String) ENGINE = MergeTree ORDER BY (service, ts)"
    )
    targets.ch.command(
        f"CREATE VIEW {db}.recent_errors AS SELECT id, ts, service, message FROM {db}.errors "
        "WHERE ts >= {since:DateTime64(3)} ORDER BY ts DESC LIMIT 100"
    )


def _spec(targets: LiveTargets) -> dict[str, Any]:
    """The fixture spec, its view and card in the run database."""
    raw = json.loads((ROOT / "tests/fixtures/live/spec_events.json").read_text())
    db = targets.database
    raw["cards"] = {f"{db}.errors": raw["cards"]["analytics.errors"]}
    [recent] = [o for o in raw["operations"] if o["id"] == "recent"]
    recent["view"] = f"{db}.recent_errors"
    return raw


async def _registered(
    served: Any, mint: Any, targets: LiveTargets, kind: str
) -> tuple[str, str, dict[str, Any]]:
    """An added source whose user reads the error events: (org, admin token, user)."""
    _errors(targets)
    profile = readonly_one(targets.version) if kind == "readonly_one" else readonly_two()
    user = targets.user(
        f"live_ready_{kind}",
        profile=profile,
        grants=[
            "GRANT SELECT ON {db}.errors TO {user}",
            "GRANT SELECT ON {db}.recent_errors TO {user}",
        ],
    )
    org = unique_org("live-ready")
    admin = token(mint, org, "analytics", "admin")
    body = {"org": org, "namespace": "analytics", "name": "events", **user}
    body["objects"] = [*user["objects"], f"{targets.database}.errors"]
    added = await post(served, admin, "live.source.add", body)
    assert added.status_code == 200, added.text[:800]
    assert added.json()["check_state"] == "pending"
    return org, admin, user


async def _approved(served: Any, admin: str, org: str, raw: dict[str, Any]) -> Any:
    where = {"org": org, "namespace": "analytics", "name": "events"}
    set_ = await post(served, admin, "live.source.set_spec", {**where, "spec": raw})
    assert set_.status_code == 200, set_.text[:800]
    digest = set_.json()["digest"]
    return digest, await post(served, admin, "live.source.approve", {**where, "digest": digest})


@pytest.mark.parametrize("kind", ["readonly_one", "readonly_two"])
async def test_a_source_is_ready_once_its_spec_is_approved(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, kind: str
) -> None:
    org, admin, user = await _registered(served, mint_test_token, live_targets, kind)
    raw = _spec(live_targets)
    digest, approved = await _approved(served, admin, org, raw)
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    listed = await post(served, admin, "live.source.list", {"org": org, "namespace": "analytics"})
    assert listed.status_code == 200, listed.text[:800]
    [row] = listed.json()["sources"]
    assert (row["check_state"], row["serving"], row["active_spec"]) == ("ready", "ready", digest)
    assert all(c["ok"] for c in row["checks"]) and row["checks"][-1]["code"] == "golden"
    assert [o["id"] for o in row["operations"]] == _OPS
    assert row["operations"][0]["address"] == f"analytics/events/{_OPS[0]}"
    assert user["credential"] not in listed.text

    # A wrong column type is refused with its column, and the approved spec stays.
    wrong = copy.deepcopy(raw)
    [event] = [o for o in wrong["operations"] if o["id"] == "event"]
    event["columns"][1]["type"] = "DateTime64(3)"
    _, refused = await _approved(served, admin, org, wrong)
    assert refused.status_code == 422, refused.text[:800]
    detail = refused.json()["detail"]
    assert detail["reason"] == "check_failed"
    [item] = detail["checks"]
    assert (item["code"], item["operation"]) == ("golden", "event")
    assert item["subject"] == (
        "column ts: the target reports DateTime64(3, 'UTC'), the spec declares DateTime64(3)"
    )
    after = await head(org, "analytics", "events")
    assert after is not None and after["active_spec"] == digest
    assert after["check_state"] == "ready"

    # A viewer sees the operations, and no host, login or check.
    viewer = token(mint_test_token, org, "analytics", "viewer")
    seen = await post(served, viewer, "live.source.list", {"org": org, "namespace": "analytics"})
    assert seen.status_code == 200, seen.text[:800]
    [shown] = seen.json()["sources"]
    assert shown.get("host") is None and shown.get("checks") is None
    assert user["login"] not in seen.text
    assert [o["id"] for o in shown["operations"]] == _OPS

    # A viewer may not set a spec.
    refused = await post(
        served,
        viewer,
        "live.source.set_spec",
        {"org": org, "namespace": "analytics", "name": "events", "spec": raw},
    )
    assert refused.status_code == 403, refused.text[:500]


async def test_the_golden_statements_are_tagged_on_the_target(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, admin, user = await _registered(served, mint_test_token, live_targets, "readonly_one")
    _, approved = await _approved(served, admin, org, _spec(live_targets))
    assert approved.status_code == 200, approved.text[:800]
    live_targets.ch.command("SYSTEM FLUSH LOGS query_log")
    logged = live_targets.ch.query(
        "SELECT DISTINCT log_comment FROM system.query_log WHERE user = {login:String} "
        "AND query_id LIKE 'loom\\_check\\_%\\_golden' AND type = 'QueryFinish'",
        parameters={"login": user["login"]},
    ).result_rows
    assert sorted(json.loads(c)["op"] for (c,) in logged) == _OPS
    assert {json.loads(c)["loom_check"] for (c,) in logged} == {12}
