"""On a live tracker database whose snapshot tables hold several snapshots per key, the
fleet reads count each instance once, from its latest snapshot, leave out retired and
non-production instances and instances not seen within the window, match a release and
every full version under it, and say when the newest counted snapshot was taken and what
they counted. Each component's test gap and risk come from its own latest snapshot."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._tracker_contract_db import TrackerContractDb

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

COUNTED = {
    "latest_per": "instance_id",
    "window_days": 7,
    "retired": "left out",
    "environments": ["production"],
}


def _billing(db: TrackerContractDb) -> Any:
    from server.tracker.store.source import TrackerSource

    return TrackerSource(db.org, db.billing)


async def test_a_release_counts_each_live_instance_once(tracker_contract_db) -> None:
    db = tracker_contract_db
    out = await _billing(db).version_exposure(db.org, db.billing, version="3.4")
    # instance 1 runs 3.4.1.7 now; 2 is deleted, 3 moved to staging, 5 is not seen in
    # the window, and 4 runs 3.40
    assert (out["instances"], out["running"], out["orgs"]) == (1, 1, 1)
    assert out["top_orgs"] == [{"org_name": "Example Corp", "instances": 1, "tiers": ["standard"]}]
    assert out["by_tier"] == [
        {"tier": "standard", "cloud": "east", "state": "running", "instances": 1}
    ]
    assert out["snapshot_at"] == db.snapshot_at.replace(tzinfo=None)
    assert out["counted"] == COUNTED
    # a stopped instance with no environment still runs its version
    other = await _billing(db).version_exposure(db.org, db.billing, version="3.40.")
    assert (other["version"], other["instances"], other["running"]) == ("3.40", 1, 0)


async def test_the_audience_reads_each_instance_s_latest_row(tracker_contract_db) -> None:
    """The scope clause applies to each instance's latest row: billing reaches the instance
    that carries its audience now, never the one that carried it before."""
    db = tracker_contract_db
    out = await _billing(db).version_exposure(db.org, db.billing, version="3.5")
    assert (out["instances"], out["orgs"]) == (1, 1)
    assert out["top_orgs"] == [{"org_name": "Moved In Corp", "instances": 1, "tiers": ["standard"]}]


async def test_version_limits_count_live_capped_instances_only(tracker_contract_db) -> None:
    db = tracker_contract_db
    rows = await _billing(db).version_limits(db.org, db.billing, version="3.4")
    # instances 1, 2 and 5 are capped; 2 is deleted and 5 is not seen in the window
    assert [(r["max"], r["instances"], r["orgs"], r["examples"]) for r in rows] == [
        ("3.4", 1, 1, ["Example Corp"])
    ]
    assert rows[0]["counted"] == COUNTED
    assert rows[0]["snapshot_at"] == db.snapshot_at.replace(tzinfo=None)


async def test_a_customer_counts_its_current_instances(tracker_contract_db) -> None:
    db = tracker_contract_db
    state = await _billing(db).customer_state(db.org, db.billing, org_name="Example Corp")
    inst = state["instances"]
    assert (inst["count"], inst["running"], inst["versions"]) == (1, 1, ["3.4.1.7"])
    assert inst["snapshot_at"] == db.snapshot_at.replace(tzinfo=None)
    assert inst["counted"] == COUNTED


async def test_each_component_reads_its_own_latest_snapshot(tracker_contract_db) -> None:
    db = tracker_contract_db
    gaps = await _billing(db).test_gap_components(db.org, db.billing, min_bugs=20)
    # Billing's latest snapshot is older than Widgets' latest, and Legacy's is past the window
    assert [(g["component"], g["total_bugs"], g["gap_ratio"]) for g in gaps] == [
        ("Billing", 40, 0.5),
        ("Widgets", 25, 0.2),
    ]
    risk = await _billing(db).component_risk_latest(db.org, db.billing, ["Widgets", "Legacy"])
    assert risk["Widgets"]["bugs_without_test"] == 5
    # each row says when its snapshot was taken and what it counted, and Legacy, with no
    # snapshot in the window, what the read counted alone
    counted = {"latest_per": "component", "window_days": 7}
    assert all(r["counted"] == counted for r in (*gaps, risk["Widgets"]))
    assert risk["Legacy"] == {"counted": counted}
    # Widgets' latest snapshot is as old as the newest instance snapshot
    assert risk["Widgets"]["snapshot_at"] == db.snapshot_at.replace(tzinfo=None)
    assert gaps[1]["snapshot_at"] == db.snapshot_at.replace(tzinfo=None).isoformat()


async def test_the_answer_says_what_it_counted(tracker_contract_db) -> None:
    from server.tracker.app import router

    db = tracker_contract_db
    ans = await router.answer(
        "",
        org=db.org,
        tracker_namespace=db.billing,
        anchors={"versions": ["3.4"], "words": ["instances"]},
    )
    sec = ans.sections[0]
    assert (sec.template, sec.status) == ("version_exposure", "served")
    assert sec.rows["counted"] == COUNTED
    assert sec.rows["snapshot_at"] == db.snapshot_at.replace(tzinfo=None).isoformat()
    assert router.render_lines(ans)[0] == (
        f"Release 3.4: 1 instance(s) (1 running) across 1 org(s) at "
        f"{db.snapshot_at.date().isoformat()}; counted: latest per instance_id in 7 days, "
        "retired left out, environments production or unset."
    )
