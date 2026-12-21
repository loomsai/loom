"""The seed vocabulary passes the check a registration does, and no spelling or inverse
repeats across it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.identity.domain import relations
from server.identity.domain.relation_seed import SEED

_DASHBOARD = Path(__file__).resolve().parents[2] / "frontend/src/api/structure.ts"


@pytest.mark.parametrize("rel", SEED, ids=lambda r: r.name)
def test_every_seed_relation_passes_the_registration_check(rel: relations.RelationDef) -> None:
    others = relations.index([]).relations
    rest = relations.RelationIndex(
        relations={n: d for n, d in others.items() if n != rel.name}, spellings={}
    )
    assert relations.check_definition(rel, rest, attributes_max=1) is None
    assert (rel.origin, rel.status, rel.direction, rel.cardinality, rel.attributes) == (
        "seed",
        "accepted",
        None,
        "",
        (),
    )
    assert rel.description and "\n" not in rel.description


def test_the_seed_names_the_eleven_relations() -> None:
    assert [r.name for r in SEED] == [
        "references",
        "duplicate_of",
        "parent_of",
        "blocks",
        "fixes",
        "reverts",
        "backport_of",
        "caused_by",
        "mentions",
        "member_of",
        "moved_to",
    ]


def test_no_spelling_repeats_and_every_inverse_is_unique() -> None:
    spellings = [relations.fold(s) for r in SEED for s, _inverse in r.spellings()]
    assert len(spellings) == len(set(spellings))
    inverses = [r.inverse for r in SEED]
    assert all(inverses) and len(inverses) == len(set(inverses))
    assert len(relations.index([]).spellings) == len(spellings)


def test_the_stored_tracker_spellings_are_aliases() -> None:
    ix = relations.index([])
    assert ix.spellings["related_to"] == ("references", False)
    assert ix.spellings["backports"] == ("backport_of", False)


def test_the_dashboard_lists_the_seed_names() -> None:
    # The relation dialog offers "Follow the seed" for a namespace entry of one of them.
    text = _DASHBOARD.read_text(encoding="utf-8")
    block = re.search(r"SEED_RELATIONS: readonly string\[\] = \[(.*?)\];", text, re.S)
    assert block, "SEED_RELATIONS is missing from the dashboard's structure API"
    assert re.findall(r'"([a-z_]+)"', block.group(1)) == [r.name for r in SEED]
