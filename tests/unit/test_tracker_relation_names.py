"""The tracker contract names relations the registry holds, and its readers ask for them by
name: each relation the contract page, the served column note and the readers' literal
relation lists name is in the seed vocabulary, and `RelationNames` maps every forward
spelling of the namespace's accepted and retired relations to its relation name."""

from __future__ import annotations

import ast
import re

from server.core.paths import REPO_ROOT
from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.tracker.domain import contract as rc
from server.tracker.domain.relation_names import RelationNames

SEED = RelationNames.of(relations.index(()))


def _unregistered(text: str) -> list[str]:
    """The backticked words of `text` that no seed relation spells."""
    return [w for w in re.findall(r"`(\w+)`", text) if w not in SEED.by_spelling]


def _rel_type_row() -> str:
    page = (REPO_ROOT / "docs/features/tracker/record-contract.md").read_text()
    (row,) = [line for line in page.splitlines() if line.startswith("| `rel_type`")]
    return row.split("|")[3]


def test_every_contract_relation_is_a_seed_relation_name() -> None:
    seed = relations.index(())
    for name in rc.CONTRACT_RELATIONS:
        assert name in seed.relations, name
        assert SEED.by_spelling[name] == name


def test_the_contract_page_and_the_served_note_name_only_registry_relations() -> None:
    assert _unregistered(_rel_type_row()) == []
    (edges,) = [t for t in rc.catalogue()["tables"] if t["table"] == "edges"]
    (note,) = [c["note"] for c in edges["columns"] if c["name"] == "rel_type"]
    assert all(w in SEED.by_spelling for w in note.split(", or ")[0].split(" / "))
    # a relation the registry lacks fails the check
    assert _unregistered(_rel_type_row().replace("`reverts`", "`tested_by`")) == ["tested_by"]


def _literal_relations(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, word) of each string literal a call passes as the relation list of
    `edges_from` (its fourth argument or `rel_types=`) or to `_spellings`."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        args: list[ast.expr] = []
        if node.func.attr == "edges_from":
            args = node.args[3:4] + [k.value for k in node.keywords if k.arg == "rel_types"]
        elif node.func.attr == "_spellings":
            args = list(node.args)
        for arg in args:
            items = arg.elts if isinstance(arg, ast.List | ast.Tuple) else [arg]
            found += [
                (node.lineno, item.value)
                for item in items
                if isinstance(item, ast.Constant) and isinstance(item.value, str)
            ]
    return found


def test_readers_ask_only_for_contract_relations() -> None:
    stray: list[str] = []
    seen = 0
    for package in ("server/tracker", "server/code"):
        for path in sorted((REPO_ROOT / package).rglob("*.py")):
            for line, word in _literal_relations(ast.parse(path.read_text())):
                seen += 1
                if word not in rc.CONTRACT_RELATIONS:
                    stray.append(f"{path.relative_to(REPO_ROOT)}:{line}: {word}")
    assert seen and not stray, stray


def test_a_literal_the_contract_lacks_is_found() -> None:
    tree = ast.parse("async def f(s):\n    await s.edges_from(o, n, refs, ['fixes', 'tested_by'])")
    assert [w for _, w in _literal_relations(tree)] == ["fixes", "tested_by"]


def test_names_map_each_forward_spelling_to_its_relation() -> None:
    assert SEED.spellings(rc.REL_REFERENCES) == ["references", "related_to"]
    assert SEED.spellings(rc.REL_BACKPORT_OF, rc.REL_FIXES) == ["backport_of", "backports", "fixes"]
    assert SEED.spellings("no_such_relation") == [] and SEED.spellings() == []
    assert SEED.names(["backports", "fixes", "related_to"]) == [
        "backport_of",
        "fixes",
        "references",
    ]
    # an inverse states the other direction, which an edge row cannot: it is not served
    assert "fixed_by" not in SEED.by_spelling and "backported_as" not in SEED.by_spelling
    assert SEED.every() == sorted(SEED.by_spelling)


def test_a_retired_relation_keeps_its_spellings() -> None:
    retired = RelationNames.of(relations.index([RelationDef("backport_of", status="tombstoned")]))
    assert retired.spellings(rc.REL_BACKPORT_OF) == ["backport_of", "backports"]


def test_a_namespace_entry_moves_or_drops_a_spelling() -> None:
    # the namespace keeps `backport_of` without its alias: `backports` rows are not served
    own = RelationDef("backport_of", inverse="backported_as", from_types=("item",))
    assert RelationNames.of(relations.index([own])).spellings(rc.REL_BACKPORT_OF) == ["backport_of"]
    # a spelling two namespace entries claim is dropped, so neither relation serves it
    claims = [
        RelationDef("ships", inverse="shipped_by", aliases=("released",)),
        RelationDef("deploys", inverse="deployed_by", aliases=("released",)),
    ]
    names = RelationNames.of(relations.index(claims))
    assert "released" not in names.by_spelling
    assert names.spellings("ships", "deploys") == ["deploys", "ships"]


def test_a_pending_relation_and_a_memory_verb_are_not_served() -> None:
    pending = RelationDef("ships", inverse="shipped_by", aliases=("released",), status="pending")
    names = RelationNames.of(relations.index([pending, RelationDef("tested_by")]))
    assert names.spellings("ships", "tested_by") == []
    assert {"ships", "released", "tested_by"}.isdisjoint(names.by_spelling)
    # a pending entry of a seed name replaces the seed's, so the relation waits for acceptance
    override = RelationDef("references", aliases=("see_also",), status="pending")
    assert RelationNames.of(relations.index([override])).spellings(rc.REL_REFERENCES) == []
    # a memory verb under a seed name takes the seed's relation fields, and stays served
    verb = RelationDef("references", description="a memory verb")
    assert RelationNames.of(relations.index([verb])).spellings(rc.REL_REFERENCES) == [
        "references",
        "related_to",
    ]
