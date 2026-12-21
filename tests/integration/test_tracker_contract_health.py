"""A source's readiness and features on ClickHouse, on the shared tracker database. While
its `core_incidents` holds the root-cause columns under the source's own names, the
incident's root cause is served through the built-in aliases; once they are dropped it is
named not provided. The vector feature is advertised only once a sampled row holds a real
vector, and `tracker.contract` with the source answers the readiness `tracker.source.check`
answers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration._tracker_contract_db import INCIDENTS, TrackerContractDb, doc_id

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

# The root-cause columns under the source's own names, served by the built-in aliases
_CAUSE = {
    "rca_confidence": "root_cause_confidence",
    "rca_caused_by_prs": "caused_by_prs",
    "rca_fix_prs": "fix_prs",
    "rca_notes": "root_cause_notes",
}
_INCIDENT = 4711


def _alter(ch_client: Any, db: TrackerContractDb, table: str, actions: list[str]) -> None:
    """Change `table`'s schema, then drop the cached contract report and reads, so the
    next read checks the source again."""
    from server.tracker.store.source import contract_reports, reset_cache_for_tests

    ch_client.command(
        f"ALTER TABLE {db.database}.{table} {', '.join(actions)}", settings={"mutations_sync": 2}
    )
    contract_reports.reset_for_tests()
    reset_cache_for_tests()


def _viewer(org: str, namespaces: list[str]) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject="tracker-reader",
            org=org,
            namespaces=tuple(namespaces),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )


async def _incident(db: TrackerContractDb) -> dict[str, Any]:
    from server.tracker.api.models import TrackerAnswerInput
    from server.tracker.app.handlers import handle_tracker_answer

    out = await handle_tracker_answer(
        TrackerAnswerInput(
            org=db.org, namespace=db.widgets, question=f"what caused incident #{_INCIDENT}"
        )
    )
    return {
        "section": next(s for s in out.sections if s["template"] == "incident_context"),
        "lines": out.lines,
    }


async def test_the_root_cause_is_served_where_the_source_has_its_columns(
    tracker_contract_db: TrackerContractDb, ch_client: Any
) -> None:
    """The cause columns under the source's own names are served through the built-in
    aliases; without them the incident is served and its root cause named not provided."""
    db = tracker_contract_db
    _alter(
        ch_client,
        db,
        "core_incidents",
        [f"RENAME COLUMN {logical} TO {own}" for logical, own in _CAUSE.items()],
    )
    sid = f"{INCIDENTS}#{_INCIDENT}"
    ch_client.insert(
        f"{db.database}.core_incidents",
        [
            [
                doc_id("core_incident", sid),
                sid,
                "Reader cache crash",
                "Widgets",
                datetime.now(UTC),
                "high",
                ["acme/widgets#19"],
                ["acme/widgets#21"],
                "A reader cache entry outlived its buffer.",
            ]
        ],
        column_names=[
            "id",
            "source_id",
            "title",
            "primary_component",
            "created_at",
            *_CAUSE.values(),
        ],
    )
    _viewer(db.org, [db.widgets])

    served = await _incident(db)
    assert served["section"]["status"] == "served"
    assert served["section"]["rows"]["rca"]["confidence"] == "high"
    assert served["section"]["rows"]["rca"]["fix_prs"] == ["acme/widgets#21"]
    assert "rca" not in served["section"].get("parts_not_provided", {})

    _alter(ch_client, db, "core_incidents", [f"DROP COLUMN {own}" for own in _CAUSE.values()])
    partial = await _incident(db)
    assert partial["section"]["status"] == "served"
    assert partial["section"]["rows"]["doc"]["source_id"] == sid
    assert "rca" not in partial["section"]["rows"]
    assert partial["section"]["parts_not_provided"]["rca"] == [
        "core_incidents.rca_confidence",
        "core_incidents.rca_caused_by_prs",
        "core_incidents.rca_fix_prs",
    ]
    assert any("rca not provided" in line for line in partial["lines"])


async def test_readiness_and_features_follow_the_sampled_data(
    tracker_contract_db: TrackerContractDb, ch_client: Any
) -> None:
    """`tracker.source.check` advertises the vector feature only once a sampled row holds
    a real vector: empty, then zero vectors leave it off. `tracker.contract` with the
    source answers the readiness of the check's report."""
    from server.tracker.api.models import TrackerContractInput, TrackerSourceCheckInput
    from server.tracker.app.sources import handle_tracker_contract, handle_tracker_source_check

    db = tracker_contract_db
    _viewer(db.org, [db.public])
    now = datetime.now(UTC)
    # (verdict, advertised, the vector an issue and a PR gain first): the shared rows
    # hold no vector
    steps = (
        ("empty", False, None),
        ("zero", False, [0.0, 0.0, 0.0]),
        ("real", True, [0.25, -0.5, 1.0]),
    )
    for number, (sample, advertised, vector) in enumerate(steps, start=41):
        sid = f"acme/widgets#{number}"
        if vector is not None:
            for table, kind in (("github_issues", "github_issue"), ("github_prs", "github_pr")):
                ch_client.insert(
                    f"{db.database}.{table}",
                    [[doc_id(kind, sid), sid, number, "Reader cache crash", now, vector]],
                    column_names=["id", "source_id", "number", "title", "created_at", "embedding"],
                )
        check = await handle_tracker_source_check(
            TrackerSourceCheckInput(org=db.org, name=db.source)
        )
        assert check.reachable, check.contract
        assert check.contract["features"]["vector"] is advertised, sample
        assert check.contract["feature_samples"]["vector"] == {
            "github_issues": sample,
            "github_prs": sample,
        }
        readiness = {r.template: r for r in check.readiness}
        assert readiness["incident_context"].status == "ready"
        assert all(r.status != "unchecked" for r in check.readiness)

        contract = await handle_tracker_contract(TrackerContractInput(org=db.org, source=db.source))
        assert [r.model_dump() for r in contract.readiness] == [
            r.model_dump() for r in check.readiness
        ]
