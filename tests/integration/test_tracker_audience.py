"""Restricted tracker namespaces with disjoint audiences read disjoint rows of one live
tracker database, a namespace without an audience reads nothing, an edge to or from a row
out of reach changes nothing an answer says, and a declared audience applies on the next
read."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from tests.integration._tracker_contract_db import CASES, INCIDENTS, TrackerContractDb

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]


def _source(db: TrackerContractDb, ns: str) -> Any:
    from server.tracker.store.source import TrackerSource

    return TrackerSource(db.org, ns)


def _declare(monkeypatch: pytest.MonkeyPatch, ns: str, audience: dict[str, Any]) -> None:
    """`ns` declares `audience` in the sources JSON from the next read on."""
    from server.settings import settings

    raw = json.loads(settings.tracker_sources_json)
    raw["namespaces"][ns]["audience"] = audience
    monkeypatch.setattr(settings, "tracker_sources_json", json.dumps(raw))


async def _ids(db: TrackerContractDb, ns: str) -> set[str]:
    """The source ids the restricted reads and the item read return on `ns`."""
    s = _source(db, ns)
    seen: set[str] = set()
    for rows in (
        await s.incidents_in_area(db.org, ns, term="outage", days=30),
        await s.escalations_in_area(db.org, ns, term="outage", days=30),
    ):
        seen |= {r["source_id"] for r in rows}
    state = await s.customer_state(db.org, ns, org_name="Example Corp")
    seen |= {r["source_id"] for part in ("escalations", "incidents") for r in state.get(part, [])}
    items = await s.items_by_number(db.org, ns, [1, 2, 21, 22])
    seen |= {f"{r['repo']}#{r['number']}" for r in items.values()}
    return seen


async def test_disjoint_audiences_read_disjoint_rows(tracker_contract_db) -> None:
    from server.tracker.domain.columns import INSTANCES
    from server.tracker.domain.errors import AudienceRequired

    db = tracker_contract_db
    widgets, billing = await _ids(db, db.widgets), await _ids(db, db.billing)
    assert {f"{INCIDENTS}#7", "acme/widgets#1", "acme/widgets#2"} <= widgets
    assert {f"{CASES}#5", "acme/billing#21", "acme/billing#22"} <= billing
    assert not widgets & billing
    # the instances carry the billing audience's value; widgets declares no value
    exposure = await _source(db, db.billing).version_exposure(db.org, db.billing, version="3.4")
    assert exposure["instances"] == 1
    with pytest.raises(AudienceRequired) as refused:
        await _source(db, db.widgets).version_exposure(db.org, db.widgets, version="3.4")
    assert refused.value.lacking == [f"audience:{INSTANCES}"]


async def test_a_namespace_without_an_audience_serves_nothing_and_fails_its_check(
    tracker_contract_db,
) -> None:
    from server.tracker.app import contract, router
    from server.tracker.app.sources import audience_checks
    from server.tracker.domain import sources

    db = tracker_contract_db
    ans = await router.answer(
        "customer escalations for Example Corp", org=db.org, tracker_namespace=db.none
    )
    assert ans.sections and all(s.status == "not_provided" for s in ans.sections)
    assert all(s.lacking == ["audience"] for s in ans.sections)
    report = await contract.check(db.source, db.database)
    entries = [e for e in sources.namespace_entries().values() if e.source == db.source]
    checks = await audience_checks(
        db.source,
        db.database,
        report,
        entries,
        admin={e.namespace for e in entries},
        deadline=time.monotonic() + 10,
    )
    by_ns = {c.namespace: c for c in checks}
    assert set(by_ns) == {db.widgets, db.billing, db.none}
    assert not by_ns[db.none].ok and db.none in by_ns[db.none].problem
    assert by_ns[db.billing].ok and by_ns[db.billing].tables["support_cases"] == "containers+values"
    assert by_ns[db.widgets].tables["slack_incidents"] == "configured container"
    assert by_ns[db.widgets].unmatched_containers == []


async def test_an_edge_to_a_row_out_of_reach_changes_nothing_the_item_says(
    tracker_contract_db, ch_client, monkeypatch
) -> None:
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers
    from server.tracker.store.source import reset_cache_for_tests

    db = tracker_contract_db

    async def item(ns: str, number: int) -> dict[str, Any]:
        out = await handlers.handle_tracker_item(
            TrackerItemInput(org=db.org, namespace=ns, numbers=[number])
        )
        return out.model_dump(mode="json")

    # the edge is there: an audience that reaches both of its ends reads it
    _declare(monkeypatch, db.none, {"containers": ["acme/widgets", CASES]})
    reached = await _source(db, db.none).edges_from(db.org, db.none, ["acme/widgets#2"])
    assert [(e["rel_type"], e["dst_ref"]) for e in reached] == [("caused_by", f"{CASES}#5")]
    # one that reaches the case but not the issue reads no edge of the issue
    assert await _source(db, db.billing).edges_from(db.org, db.billing, ["acme/widgets#2"]) == []
    with_edge = await item(db.widgets, 2)
    (fact,) = [i["tracker"] for i in with_edge["items"]]
    assert "caused_by" not in fact
    ch_client.command(
        f"ALTER TABLE {db.database}.edges DELETE WHERE to_type = 'support_case' "
        "SETTINGS mutations_sync = 2"
    )
    reset_cache_for_tests()
    assert await item(db.widgets, 2) == with_edge
    # the public namespace reads its own repositories only
    public = await handlers.handle_tracker_item(
        TrackerItemInput(org=db.org, namespace=db.public, numbers=[21, 2])
    )
    assert public.items == []


async def test_each_audience_reads_its_own_context_and_no_other(
    tracker_contract_db, monkeypatch
) -> None:
    from server.tracker.domain.errors import AudienceRequired

    db = tracker_contract_db
    widgets, billing = _source(db, db.widgets), _source(db, db.billing)
    incident = await widgets.incident_context(db.org, db.widgets, number=7)
    assert incident["doc"]["source_id"] == f"{INCIDENTS}#7"
    escalation = await billing.escalation_context(db.org, db.billing, number=5)
    assert escalation["doc"]["source_id"] == f"{CASES}#5"
    # the far end of the case's edge is a widgets issue, outside the billing repositories
    assert escalation["links"] == []
    # the other audience's record: no head, so no context
    assert await billing.incident_context(db.org, db.billing, number=7) == {}
    assert await widgets.escalation_context(db.org, db.widgets, number=5) == {}
    # containers only, without the incident repository: the lifecycle table is refused,
    # so an incident the audience does not reach is not provided, never an empty one
    _declare(monkeypatch, db.billing, {"containers": ["acme/billing", CASES]})
    with pytest.raises(AudienceRequired) as refused:
        await _source(db, db.billing).incident_context(db.org, db.billing, number=7)
    assert refused.value.lacking == ["audience:slack_incidents"]


async def test_an_item_of_another_audience_reads_as_a_missing_one(tracker_contract_db) -> None:
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers

    db = tracker_contract_db

    async def item(number: int) -> dict[str, Any]:
        out = await handlers.handle_tracker_item(
            TrackerItemInput(org=db.org, namespace=db.widgets, numbers=[number])
        )
        return out.model_dump(mode="json")

    theirs, nobodys = await item(22), await item(999)
    assert theirs["items"] == nobodys["items"] == []
    assert {k: v for k, v in theirs.items() if k != "unknown"} == {
        k: v for k, v in nobodys.items() if k != "unknown"
    }


async def test_the_links_of_an_issue_out_of_reach_read_as_those_of_a_missing_one(
    tracker_contract_db, monkeypatch
) -> None:
    from server.tracker.app.handlers import links_record

    db = tracker_contract_db

    async def record(number: int) -> dict[str, Any]:
        src = _source(db, db.billing)
        return await links_record(src, db.org, db.billing, issue=number, pr=0)

    # the audience reaches the private issue: the public PR that fixes it is linked
    assert await record(22) == {"status": "served", "numbers": [31]}
    # values only: the private issue is out of reach, and so are its links
    _declare(monkeypatch, db.billing, {"values": ["billing"]})
    assert await record(22) == await record(999) == {"status": "empty", "numbers": []}


async def test_an_edge_a_ref_out_of_reach_asserts_links_nothing(
    tracker_contract_db, monkeypatch
) -> None:
    """A graph read asks for one ref per repository of the namespace: the PR and the issue
    numbered 9, or the two issues numbered 8. When one of a pair is out of reach, the edge
    it asserts to the other is not the other's edge, and links nothing."""
    from server.tracker.app.handlers import links_record

    db = tracker_contract_db
    # both repositories, and the private rows of acme/widgets only
    _declare(monkeypatch, db.none, {"containers": ["acme/widgets"]})
    src = _source(db, db.none)
    assert await src.edges_from(db.org, db.none, ["acme/billing#9", "acme/widgets#9"]) == []
    empty = {"status": "empty", "numbers": []}
    assert await links_record(src, db.org, db.none, issue=0, pr=9) == empty
    assert await src.duplicates_of(db.org, db.none, number=8) == []
    # an audience that reaches both ends of each edge reads it
    _declare(monkeypatch, db.none, {"containers": ["acme/widgets", "acme/billing"]})
    src = _source(db, db.none)
    served = {"status": "served", "numbers": [9]}
    assert await links_record(src, db.org, db.none, issue=0, pr=9) == served
    dups = await src.duplicates_of(db.org, db.none, number=8)
    assert [(d["rel_type"], d["direction"], d["source_id"]) for d in dups] == [
        ("duplicate_of", "out", "acme/widgets#8")
    ]


async def test_a_pr_blamed_only_by_an_issue_out_of_reach_is_not_labelled_caused(
    tracker_contract_db, monkeypatch
) -> None:
    """The risk calibration labels a PR an issue was traced to. An issue the namespace does
    not read changes no label: the billing audience reads PR 9 but not the widgets issue
    that blames it."""
    db = tracker_contract_db

    async def caused(ns: str) -> dict[int, int]:
        rows = await _source(db, ns).merged_pr_outcomes(db.org, ns, months=1)
        return {r["pr_number"]: r["caused"] for r in rows}

    assert await caused(db.billing) == {9: 0, 31: 0}
    # an audience that reads the issue too reads its blame
    _declare(monkeypatch, db.none, {"containers": ["acme/widgets", "acme/billing"]})
    assert await caused(db.none) == {9: 1, 31: 0}


async def _registered(db: TrackerContractDb) -> str:
    """The widgets namespace again, in a source registered from the dashboard."""
    from server.boot import _register_tracker_namespaces_once
    from server.core.ch import get_client
    from server.tracker.app import registry_sources
    from server.tracker.domain.sources import DbSource
    from tests.integration._resources import ch_target

    target = ch_target()
    name, ns = f"{db.source}r", f"{db.widgets}-r"
    spec = {**db.namespaces()[db.widgets], "join_policy": ""}
    await registry_sources.insert_source(
        DbSource(
            org=db.org,
            name=name,
            host=target["host"],
            port=int(target["port"]),
            secure=bool(target["secure"]),
            database=db.database,
            user=db.user,
            password=db.password,
            namespaces={ns: spec},
            created_by="alice",
        )
    )
    assert not await _register_tracker_namespaces_once(get_client())
    return name


async def test_a_declared_audience_applies_on_the_next_read(tracker_contract_db) -> None:
    from server.auth.context import set_current_auth
    from server.tracker.api.models import TrackerSourceSetAudienceInput
    from server.tracker.app import registry_sources
    from server.tracker.app.sources import handle_tracker_source_set_audience

    db = tracker_contract_db
    name = await _registered(db)
    ns = f"{db.widgets}-r"
    try:
        before = await _source(db, ns).escalations_in_area(db.org, ns, term="outage", days=30)
        assert before == []
        set_current_auth(None)  # auth off: the dev posture
        out = await handle_tracker_source_set_audience(
            TrackerSourceSetAudienceInput(
                org=db.org,
                name=name,
                namespace=ns,
                audience={"containers": ["acme/widgets", INCIDENTS, CASES]},
            )
        )
        assert out.written and out.check.ok and out.check.unmatched_containers == []
        after = await _source(db, ns).escalations_in_area(db.org, ns, term="outage", days=30)
        assert [r["source_id"] for r in after] == [f"{CASES}#5"]
    finally:
        await registry_sources.deactivate_source(db.org, name)


async def test_tracker_source_set_audience_out_of_reach_answers_as_missing(
    tracker_contract_db,
) -> None:
    """A principal of another org gets, for a registered source, the answer a source
    nobody registered gets; a member of the org who administers none of its namespaces
    is refused. Neither changes the stored row."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.errors import AuthInsufficientError, LoomServerError
    from server.operations.base import Role
    from server.tracker.api.models import TrackerSourceSetAudienceInput
    from server.tracker.app import registry_sources
    from server.tracker.app.sources import handle_tracker_source_set_audience

    db = tracker_contract_db
    name = await _registered(db)
    ns = f"{db.widgets}-r"

    def stored() -> str:
        return json.dumps(registry_sources.find(db.org, name).namespaces, sort_keys=True)

    before = stored()

    async def refusal(source: str) -> LoomServerError:
        with pytest.raises(LoomServerError) as e:
            await handle_tracker_source_set_audience(
                TrackerSourceSetAudienceInput(
                    org=db.org, name=source, namespace=ns, audience={"containers": [CASES]}
                )
            )
        return e.value

    try:
        set_current_auth(
            AuthInfo(
                subject="eve",
                org=f"{db.org}-other",
                namespaces=("*",),
                roles=(Role.ADMIN,),
                is_service_account=False,
            )
        )
        real, missing = await refusal(name), await refusal("no-such-source")
        assert isinstance(real, AuthInsufficientError)
        assert real.to_detail() == missing.to_detail()
        set_current_auth(
            AuthInfo(
                subject="mallory",
                org=db.org,
                namespaces=(ns,),
                roles=(Role.WRITER,),
                is_service_account=False,
            )
        )
        assert isinstance(await refusal(name), AuthInsufficientError)
        await registry_sources.refresh_db_sources(force=True)
        assert stored() == before
    finally:
        set_current_auth(None)
        await registry_sources.deactivate_source(db.org, name)
