# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A ClickHouse operation's statement is estimated on the registered target before it
runs, against real users on the test's own server, through the real HTTP router in this
process: an estimate over the source's ceiling refuses the call naming the parameter that
narrows it, and only the estimate reaches the target; a call for its estimate alone
answers the estimate its run carries and reads no rows; the counts show only for tables
attested free of row policies; a range wider than the operation reads is refused before
anything is sent; and a window that ends inside the operation's ingestion lag is
provisional."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org
from tests.integration.test_live_registration_ready import _approved, _errors, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

# An operation over a table whose row policy shows the reader only `api` rows.
_RESTRICTED = {
    "id": "restricted_count",
    "title": "Restricted rows",
    "description": "How many rows of the restricted table the reader sees.",
    "sql": "SELECT count() AS n FROM restricted",
    "columns": [{"name": "n", "type": "UInt64"}],
}
_WINDOW = {"start": "now-1h", "end": "now"}


async def _source(
    served: Any, mint: Any, targets: LiveTargets, *, rows: int, ceiling: int = 1_000_000_000
) -> tuple[str, str, dict[str, Any]]:
    """An approved source over `rows` error events of the last hour, whose ceiling is
    `ceiling` and whose `errors` table alone is attested: (org, viewer token, user)."""
    _errors(targets)
    db = targets.database
    targets.ch.command(
        f"CREATE TABLE {db}.restricted (id UInt64, service String) ENGINE = MergeTree ORDER BY id"
    )
    targets.ch.command(f"INSERT INTO {db}.restricted VALUES (1, 'api'), (2, 'web'), (3, 'web')")
    targets.ch.command(
        f"INSERT INTO {db}.errors (id, ts, service, level, message) SELECT number + 1, "
        "now64(3) - toIntervalSecond(number % 3000), if(number % 2 = 0, 'api', 'web'), "
        f"'error', 'example' FROM numbers({rows})"
    )
    user = targets.user(
        "live_estimate",
        grants=[
            "GRANT SELECT ON {db}.errors TO {user}",
            "GRANT SELECT ON {db}.recent_errors TO {user}",
            "GRANT SELECT ON {db}.restricted TO {user}",
        ],
    )
    login = user["login"]
    targets.run(
        f"CREATE ROW POLICY {login}_api ON {db}.restricted FOR SELECT "
        f"USING service = 'api' TO {login}",
        f"DROP ROW POLICY IF EXISTS {login}_api ON {db}.restricted",
    )
    org = unique_org("live-estimate")
    admin = token(mint, org, "analytics", "admin")
    body = {
        "org": org,
        "namespace": "analytics",
        "name": "events",
        **user,
        "objects": [*user["objects"], f"{db}.errors", f"{db}.restricted"],
        "attested_objects": [f"{db}.errors"],
        "limits": {"estimate_max_rows": ceiling},
    }
    added = await post(served, admin, "live.source.add", body)
    assert added.status_code == 200, added.text[:800]
    raw = _spec(targets)
    raw["operations"].append(_RESTRICTED)
    _, approved = await _approved(served, admin, org, raw)
    assert approved.status_code == 200, approved.text[:800]
    return org, token(mint, org, "analytics", "viewer"), user


async def _query(served: Any, bearer: str, org: str, *calls: dict[str, Any]) -> Any:
    answered = await post(served, bearer, "live.query", {"org": org, "calls": list(calls)})
    assert answered.status_code == 200, answered.text[:800]
    return answered.json()


def _sent(targets: LiveTargets, request_id: str) -> list[str]:
    """The parts (`estimate`, `run`, `kill`) of the request's statements that ended on the
    target, in order."""
    targets.ch.command("SYSTEM FLUSH LOGS query_log")
    rows = targets.ch.query(
        "SELECT query_id FROM system.query_log WHERE query_id LIKE {prefix:String} "
        "AND type != 'QueryStart' ORDER BY event_time_microseconds",
        parameters={"prefix": f"loom\\_{request_id}\\_%"},
    )
    return [r[0].rsplit("_", 1)[1] for r in rows.result_rows]


def _no_read_counts(out: dict[str, Any]) -> None:
    for call in out["calls"]:
        stats = call.get("stats") or {}
        assert stats.get("rows_read") is None and stats.get("bytes_read") is None


async def test_an_estimate_over_the_ceiling_sends_only_the_estimate(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, _ = await _source(served, mint_test_token, live_targets, rows=2000, ceiling=1000)
    out = await _query(
        served, viewer, org, {"op": "analytics/events/errors_by_service", "params": _WINDOW}
    )
    [call] = out["calls"]
    assert (call["status"], call["reason"]) == ("refused", "estimate_over_budget")
    assert call["rewrite"]["params"] == ["service"]
    assert call["rewrite"]["text"].startswith("This call would read about 2,000 rows")
    estimate = call["estimate"]
    assert (estimate["rows"], estimate["ceiling"], estimate["counts_withheld"]) == (
        2000,
        1000,
        False,
    )
    assert call["stats"]["upstream_calls"] == 1
    assert call.get("rows") is None
    assert _sent(live_targets, out["request_id"]) == ["estimate"]


async def test_an_estimate_alone_is_the_estimate_its_run_carries(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, _ = await _source(served, mint_test_token, live_targets, rows=3)
    call = {"op": "analytics/events/errors_by_service", "params": _WINDOW}
    alone = await _query(served, viewer, org, {**call, "estimate_only": True})
    [estimated] = alone["calls"]
    assert estimated["status"] == "ok" and estimated.get("rows") is None
    assert estimated["estimate"]["rows"] == 3 and estimated["estimate"]["estimable"]
    assert _sent(live_targets, alone["request_id"]) == ["estimate"]
    ran = await _query(served, viewer, org, call)
    [run] = ran["calls"]
    assert run["status"] == "ok" and sum(r["n"] for r in run["rows"]) == 3
    assert run["estimate"] == estimated["estimate"]
    assert run["stats"]["upstream_calls"] == 2
    assert _sent(live_targets, ran["request_id"]) == ["estimate", "run"]
    # A get operation reads by key: its estimate alone sends nothing.
    keyed = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/event", "params": {"id": 1}, "estimate_only": True},
    )
    [by_key] = keyed["calls"]
    assert by_key["estimate"]["estimable"] is False
    assert by_key["stats"]["upstream_calls"] == 0
    assert _sent(live_targets, keyed["request_id"]) == []
    for out in (alone, ran, keyed):
        _no_read_counts(out)


async def test_counts_show_only_for_tables_attested_free_of_row_policies(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, _ = await _source(served, mint_test_token, live_targets, rows=3)
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/restricted_count"},
        {"op": "analytics/events/errors_by_service", "params": _WINDOW},
    )
    restricted, attested = out["calls"]
    # The estimate counts the rows the policy hides; the run reads the reader's one.
    assert restricted["rows"] == [{"n": 1}]
    assert restricted["estimate"]["counts_withheld"] is True
    assert restricted["estimate"]["rows"] is None and restricted["estimate"]["marks"] is None
    assert attested["estimate"]["counts_withheld"] is False
    assert attested["estimate"]["rows"] == 3
    _no_read_counts(out)


async def test_a_range_wider_than_the_operation_reads_sends_nothing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, _ = await _source(served, mint_test_token, live_targets, rows=3)
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/errors_by_service", "params": {"start": "now-7d", "end": "now"}},
    )
    [call] = out["calls"]
    assert (call["status"], call["reason"]) == ("refused", "required_filter_missing")
    assert call["rewrite"]["params"] == ["start", "end"]
    assert call["rewrite"]["text"] == (
        "The range from start to end spans 7 d, wider than this operation's limit of 24 h. "
        "Narrow it and call again."
    )
    assert _sent(live_targets, out["request_id"]) == []


async def test_a_window_ending_inside_the_ingestion_lag_is_provisional(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, _ = await _source(served, mint_test_token, live_targets, rows=3)
    op = "analytics/events/errors_by_service"
    out = await _query(
        served,
        viewer,
        org,
        {"op": op, "params": _WINDOW},
        {"op": op, "params": {"start": "now-2h", "end": "now-1h"}},
    )
    recent, earlier = out["calls"]
    assert recent["provisional"] is True and earlier["provisional"] is False
    as_of = datetime.fromisoformat(recent["as_of"])
    assert as_of - datetime.fromisoformat(recent["complete_through"]) == timedelta(seconds=300)
    # The earlier window holds no rows: its answer says where to look.
    assert earlier["rows"] == [] and earlier["hint"]
    assert recent.get("hint") is None


async def test_a_reader_outside_the_namespace_estimates_nothing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, _, _ = await _source(served, mint_test_token, live_targets, rows=3)
    outsider = token(mint_test_token, org, "elsewhere", "viewer")
    out = await _query(
        served,
        outsider,
        org,
        {"op": "analytics/events/errors_by_service", "params": _WINDOW, "estimate_only": True},
    )
    [call] = out["calls"]
    assert (call["status"], call["reason"]) == ("not_found", "unknown_operation")
    assert call.get("estimate") is None
    assert _sent(live_targets, out["request_id"]) == []


async def test_an_estimate_the_target_refuses_runs_nothing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets, rows=3)
    live_targets.ch.command(f"REVOKE SELECT ON {live_targets.database}.errors FROM {user['login']}")
    out = await _query(
        served, viewer, org, {"op": "analytics/events/errors_by_service", "params": _WINDOW}
    )
    [call] = out["calls"]
    assert (call["status"], call["reason"]) == ("unavailable", "upstream_error")
    assert call["rewrite"]["class"] == "access_denied"
    assert call.get("estimate") is None
    assert "run" not in _sent(live_targets, out["request_id"])
