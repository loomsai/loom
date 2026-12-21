"""Tracker reads take relation names from the namespace's relation registry: a view that
writes the documented name and one that writes a registered alias serve the same edges
under the name, a retired relation's stored edges stay served, one namespace's
registration leaves another's answers alone, and a caller of one namespace reads none of
another's record."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._tracker_contract_db import TrackerContractDb

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

REPO = "acme/widgets"
# #300 repeats #200 and its view writes the documented relation name, under which it
# also writes the alias; #310 repeats #210 under the alias alone; `ported_from` is a
# spelling no relation in the registry maps
_EDGES = (
    (300, 200, "backport_of"),
    (300, 200, "backports"),
    (310, 210, "backports"),
    (310, 200, "ported_from"),
)


_KIND = "github_pr_private"


def _ref(number: int) -> str:
    return f"{REPO}#{number}"


@pytest.fixture
def record(
    tracker_contract_db: TrackerContractDb, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> TrackerContractDb:
    """The contract database with four private pull requests of `acme/widgets` and the
    edges between them, which the restricted `widgets` namespace reads, and `none` too
    once its audience reaches the repository."""
    from server.settings import settings
    from server.tracker.domain.item_ids import legacy_id

    db = tracker_contract_db
    raw = json.loads(settings.tracker_sources_json)
    raw["namespaces"][db.none]["audience"] = {"containers": [REPO]}
    monkeypatch.setattr(settings, "tracker_sources_json", json.dumps(raw))
    now = datetime.now(UTC)
    ch_client.insert(
        f"{db.database}.github_prs",
        [
            [str(legacy_id(_KIND, _ref(n))), _ref(n), n, n, f"Change {n}", 1, now]
            for n in (200, 210, 300, 310)
        ],
        column_names=[
            "id",
            "source_id",
            "number",
            "pr_number",
            "title",
            "is_private",
            "created_at",
        ],
    )
    ch_client.insert(
        f"{db.database}.edges",
        [
            [str(legacy_id(_KIND, _ref(a))), _KIND, str(legacy_id(_KIND, _ref(b))), _KIND, rel, now]
            for a, b, rel in _EDGES
        ],
        column_names=["from_id", "from_type", "to_id", "to_type", "rel_type", "created_at"],
    )
    return db


async def _backports(org: str, namespace: str) -> dict[int, list[int]]:
    """The `backports` fact of #300 and #310, read past the source's cache."""
    from server.tracker.app.facts import tracker_facts_for_numbers
    from server.tracker.store.source import reset_cache_for_tests

    reset_cache_for_tests()
    facts = await tracker_facts_for_numbers(org, namespace, [300, 310])
    return {n: f.get("backports", []) for n, f in sorted(facts.items())}


async def test_edges_read_under_the_namespace_relation_registry(record: TrackerContractDb) -> None:
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology
    from server.tracker.app.facts import tracker_facts_for_numbers
    from server.tracker.app.source import tracker_source
    from server.tracker.domain.contract import REL_BACKPORT_OF

    org, t1, t2 = record.org, record.widgets, record.none
    # the documented name and its alias serve the same facts, under the relation's name;
    # each side is read alone, as an edge between two numbers of one read is read once
    backports = await tracker_facts_for_numbers(org, t1, [300, 310])
    assert backports[300]["backports"] == [200] and backports[310]["backports"] == [210]
    originals = await tracker_facts_for_numbers(org, t1, [200, 210])
    assert originals[200]["backported_by"] == [300] and originals[210]["backported_by"] == [310]
    edges = await tracker_source(org, t1).edges_from(
        org, t1, [_ref(300), _ref(310)], [REL_BACKPORT_OF]
    )
    assert [(e["src_ref"], e["rel_type"], e["dst_ref"], e["direction"]) for e in edges] == [
        (_ref(300), REL_BACKPORT_OF, _ref(200), "out"),
        (_ref(310), REL_BACKPORT_OF, _ref(210), "out"),
    ]
    # an unfiltered read serves no spelling the registry does not map
    every = await tracker_source(org, t1).edges_from(org, t1, [_ref(310)])
    assert [(e["rel_type"], e["dst_ref"]) for e in every] == [(REL_BACKPORT_OF, _ref(210))]

    # the second namespace keeps the relation without its alias: there `backports`
    # rows are not served, and the first namespace answers as before
    await handle_namespace_register_ontology(
        NamespaceRegisterOntologyInput(
            org=org, namespace=t2, kind="relation_verb", name=REL_BACKPORT_OF, aliases=[]
        )
    )
    assert await _backports(org, t2) == {300: [200], 310: []}
    assert await _backports(org, t1) == {300: [200], 310: [210]}

    # a retired relation keeps its spellings, so its stored edges stay served
    await handle_namespace_register_ontology(
        NamespaceRegisterOntologyInput(
            org=org, namespace=t1, kind="relation_verb", name=REL_BACKPORT_OF, status="tombstoned"
        )
    )
    assert await _backports(org, t1) == {300: [200], 310: [210]}


async def test_a_caller_of_one_namespace_reads_none_of_another_namespaces_record(
    record: TrackerContractDb, control_plane_url: str, mint_test_token: Any
) -> None:
    org, t1, t2 = record.org, record.widgets, record.none
    token = mint_test_token(org=org, namespaces=[t2], roles=["viewer"], subject="t2-reader")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as client:
        response = await client.post(
            "/v1/tracker.item",
            json={"org": org, "namespace": t1, "numbers": [300]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 403
    assert "Change 300" not in response.text and _ref(200) not in response.text
