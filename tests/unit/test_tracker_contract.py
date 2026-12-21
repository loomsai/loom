"""The note `tracker.contract` serves beside `edges.rel_type`, the
record-contract page and the mapping editor's fixed values name the contract's
relations, and its backport relation is the name the backport readers filter
on, so a source that writes what the contract says serves its backport
lineage."""

from __future__ import annotations

import re

import pytest

import server.tracker.app.facts as f
from server.core.paths import REPO_ROOT
from server.tracker.domain import contract as rc

REPO = "acme/widgets"


@pytest.mark.asyncio
async def test_the_facts_filter_and_fact_of_read_the_same_backport_relation(monkeypatch) -> None:
    # #300 backports #200: the edge runs from the backport PR to the PR it repeats
    edges = [
        {
            "src_ref": f"{REPO}#300",
            "rel_type": rc.REL_BACKPORT_OF,
            "dst_ref": f"{REPO}#200",
            "direction": "out",
        },
        {
            "src_ref": f"{REPO}#200",
            "rel_type": rc.REL_BACKPORT_OF,
            "dst_ref": f"{REPO}#300",
            "direction": "in",
        },
    ]

    class _Source:
        def __init__(self, org=None, ns=None):
            pass

        async def items_by_number(self, org, ns, nums):
            return {n: {"repo": REPO, "number": n, "is_pr": 1} for n in nums}

        async def edges_from(self, org, ns, refs, rels):
            # the store reads only the relations asked for (`rel_type IN {rels}`)
            return [e for e in edges if e["rel_type"] in rels]

    import server.tracker.store.source as qs

    monkeypatch.setattr(qs, "TrackerSource", _Source)
    facts = await f.tracker_facts_for_numbers("acme", "tracker-acme", [200, 300])
    assert facts[200]["backported_by"] == [300] and facts[300]["backports"] == [200]


def test_the_served_note_the_page_and_the_editor_name_the_contract_relations() -> None:
    assert rc.REL_BACKPORT_OF in rc.CONTRACT_RELATIONS
    (edges,) = [t for t in rc.catalogue()["tables"] if t["table"] == "edges"]
    (note,) = [c["note"] for c in edges["columns"] if c["name"] == "rel_type"]
    assert note.split(", or ")[0].split(" / ") == list(rc.CONTRACT_RELATIONS)

    page = (REPO_ROOT / "docs/features/tracker/record-contract.md").read_text()
    (row,) = [line for line in page.splitlines() if line.startswith("| `rel_type`")]
    assert re.findall(r"`(\w+)`", row.split("|")[3]) == list(rc.CONTRACT_RELATIONS)

    editor = (REPO_ROOT / "frontend/src/flows/TrackerMapping.tsx").read_text()
    values = re.search(r"const TYPE_VALUES = \[(.*?)\];", editor, re.S)
    assert values is not None
    offered = re.findall(r'"(\w+)"', values.group(1))
    # the editor offers the names, never an alias
    assert set(rc.CONTRACT_RELATIONS) <= set(offered)
    assert not {"related_to", "backports"} & set(offered)
