"""The relation registry's pure rules: spelling folds, the registration check, the index
over the seed, link normalisation, attribute parsing and the authority settle."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta, timezone

import pytest

from server.identity.domain import relations
from server.identity.domain.relations import (
    AttributeDef,
    Normalised,
    Refusal,
    RelationDef,
    check_attributes,
    check_definition,
    fold,
    from_row,
    index,
    normalise,
    settle_authority,
)

SEED = index([])


def _check(
    rel: RelationDef, others: relations.RelationIndex = SEED, *, most: int | None = 16
) -> Refusal | None:
    return check_definition(rel, others, attributes_max=most)


@pytest.mark.parametrize(
    ("spelling", "folded"),
    [("Fixed by", "fixed_by"), ("fixed-by", "fixed_by"), ("  FIXES ", "fixes"), ("a - b", "a_b")],
)
def test_an_upstream_spelling_folds_to_a_relation_name(spelling: str, folded: str) -> None:
    assert fold(spelling) == folded


@pytest.mark.parametrize(
    ("rel", "refusal"),
    [
        (RelationDef("Fixes", inverse="x"), Refusal("relation_name", "name", "Fixes")),
        (
            RelationDef("closes", from_types=("item", "thing")),
            Refusal("relation_endpoint", "from_types[1]", "thing"),
        ),
        (
            RelationDef("closes", to_types=("entity:Person",)),
            Refusal("relation_endpoint", "to_types[0]", "entity:Person"),
        ),
        (
            RelationDef("closes", direction=("item:change", "")),
            Refusal("relation_direction", "direction", "item:change"),
        ),
        (
            RelationDef("closes", direction=("item:change", "item:issue->item")),
            Refusal("relation_direction", "direction", "item:change->item:issue->item"),
        ),
        (
            RelationDef("closes", from_types=("entity",), direction=("item:change", "item:issue")),
            Refusal("relation_direction", "direction", "item:change->item:issue"),
        ),
        (
            RelationDef("closes", inverse="Closed By"),
            Refusal("relation_name", "inverse", "Closed By"),
        ),
        (
            RelationDef("closes", aliases=("shuts", "9lives")),
            Refusal("relation_name", "aliases[1]", "9lives"),
        ),
    ],
)
def test_a_bad_definition_is_refused_with_its_field(rel: RelationDef, refusal: Refusal) -> None:
    assert _check(rel) == refusal


@pytest.mark.parametrize(
    ("attributes", "field", "detail"),
    [
        ((AttributeDef("Sev", "keyword"),), "attributes[0].name", "is not an attribute name"),
        (
            (AttributeDef("sev", "keyword"), AttributeDef("sev", "number")),
            "attributes[1].name",
            "repeats the attribute sev",
        ),
        ((AttributeDef("sev", "colour"),), "attributes[0].type", "is not one of keyword"),
        ((AttributeDef("sev", "enum"),), "attributes[0].enum", "is empty"),
        ((AttributeDef("sev", "keyword", ("a",)),), "attributes[0].enum", "lists values"),
        (
            (AttributeDef("sev", "enum", tuple(f"v{i}" for i in range(33))),),
            "attributes[0].enum",
            "lists 33 values, more than 32",
        ),
        (
            (AttributeDef("sev", "enum", ("ok", "x" * 65)),),
            "attributes[0].enum[1]",
            "is not 1 to 64",
        ),
    ],
)
def test_a_bad_attribute_is_refused_with_its_path(
    attributes: tuple[AttributeDef, ...], field: str, detail: str
) -> None:
    refused = _check(RelationDef("closes", attributes=attributes))
    assert refused is not None
    assert (refused.reason, refused.field) == ("relation_attribute", field)
    assert refused.detail.startswith(detail)


def test_more_attributes_than_the_setting_are_refused() -> None:
    rel = RelationDef(
        "closes", attributes=tuple(AttributeDef(f"a{i}", "keyword") for i in range(3))
    )
    assert _check(rel, most=3) is None
    assert _check(rel, most=2) == Refusal("relation_attributes_max", "attributes", "3")
    # No limit: the call keeps the stored attributes.
    assert _check(rel, most=None) is None


def test_a_stemmed_memory_verb_without_relation_fields_passes() -> None:
    assert _check(RelationDef("manag_by")) is None
    assert _check(RelationDef("Works At " + "x" * 190)) is None
    # A memory verb may share a seed spelling: it registered before relations existed.
    assert _check(RelationDef("causes")) is None


def test_an_alias_another_relation_spells_is_refused_naming_it() -> None:
    assert _check(RelationDef("triggers", aliases=("sets_off", "causes"))) == Refusal(
        "relation_alias_conflict", "aliases[1]", "causes", "caused_by"
    )
    # The name and the inverse are spellings too, whatever the other relation's status.
    retired = index([RelationDef("closes", inverse="closed_by", status="tombstoned")])
    assert _check(RelationDef("shuts", inverse="closes"), retired) == Refusal(
        "relation_alias_conflict", "inverse", "closes", "closes"
    )
    assert _check(RelationDef("fixed_by", inverse="fixes_up")) == Refusal(
        "relation_alias_conflict", "name", "fixed_by", "fixes"
    )


def test_an_override_of_a_seed_relation_does_not_conflict_with_the_seed_entry() -> None:
    assert (
        _check(RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue")))
        is None
    )


def test_an_entry_of_a_seed_name_is_checked_with_the_seed_fields_it_takes() -> None:
    # `blocks` overridden without `blocked_by`, which another relation then took: following
    # the seed again would spell `blocked_by` twice.
    others = index(
        [RelationDef("blocks", inverse="stopped_by"), RelationDef("halts", aliases=("blocked_by",))]
    )
    assert _check(RelationDef("blocks", description="ours"), others) == Refusal(
        "relation_alias_conflict", "inverse", "blocked_by", "halts"
    )
    assert _check(RelationDef("blocks"), SEED) is None


@pytest.mark.parametrize("status", ["accepted", "pending", "tombstoned"])
def test_a_memory_verb_yields_the_spelling_another_relation_holds(status: str) -> None:
    verb = RelationDef("fixed_by", status=status)
    # Alone with the seed: `fixed_by` stays the inverse of `fixes`.
    ix = index([verb])
    assert ix.spellings["fixed_by"] == ("fixes", True)
    assert normalise(
        ix, "fixed_by", "item:issue", "item:change", "issue/1", "change/9"
    ) == Normalised("fixes", "change/9", "issue/1", True, ix.relations["fixes"])
    # Beside an override of `fixes` registered after it: neither claim is dropped, and
    # the override is saved with its own inverse.
    override = RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue"))
    assert _check(override, index([verb])) is None
    for rows in ([verb, override], [override, verb]):
        assert index(rows).spellings["fixed_by"] == ("fixes", True)
    # A spelling no relation with fields holds is the memory verb's own.
    assert index([RelationDef("manag_by", status=status)]).spellings["manag_by"] == (
        "manag_by",
        False,
    )


def test_a_memory_verb_never_drops_a_spelling(caplog: pytest.LogCaptureFixture) -> None:
    override = RelationDef("fixes", inverse="fixed_by")
    with caplog.at_level(logging.WARNING):
        ix = index([RelationDef("fixed_by"), override, RelationDef("related_to")])
    assert ix.spellings["fixed_by"] == ("fixes", True)
    assert ix.spellings["related_to"] == ("references", False)
    assert caplog.records == []


def test_an_alias_that_is_the_relations_own_inverse_is_refused() -> None:
    assert _check(RelationDef("closes", inverse="closed_by", aliases=("closed_by",))) == Refusal(
        "relation_alias_conflict", "aliases[0]", "closed_by", "closes"
    )


def _row(name: str, **fields: object) -> dict[str, object]:
    return {
        "kind": "relation_verb",
        "name": name,
        "status": "accepted",
        "description": "",
        "cardinality": "",
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": [],
        **fields,
    }


def test_a_stored_row_parses_into_its_definition() -> None:
    row = _row(
        "fixes",
        inverse="fixed_by",
        direction="item:change->item:issue",
        authority_class="strong",
        from_types=["item:change"],
        to_types=["item:issue"],
        attributes=json.dumps([{"name": "sev", "type": "enum", "enum": ["low"], "required": True}]),
        aliases=["closes"],
        cardinality="many",
        status="pending",
    )
    assert from_row(row) == RelationDef(
        "fixes",
        inverse="fixed_by",
        direction=("item:change", "item:issue"),
        authority_class="strong",
        from_types=("item:change",),
        to_types=("item:issue",),
        attributes=(AttributeDef("sev", "enum", ("low",), True),),
        aliases=("closes",),
        cardinality="many",
        status="pending",
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"attributes": "not json"},
        {"attributes": json.dumps([{"name": "sev", "type": "colour"}])},
        {"attributes": json.dumps({"name": "sev"})},
        {"direction": "item:change"},
        {"authority_class": "absolute"},
    ],
)
def test_a_row_this_build_cannot_parse_is_none(fields: dict[str, object]) -> None:
    assert from_row(_row("fixes", **fields)) is None


def test_attributes_round_trip_through_the_stored_json() -> None:
    attributes = (
        AttributeDef("sev", "enum", ("low", "high"), True),
        AttributeDef("at", "datetime"),
    )
    stored = relations.attributes_json(attributes)
    assert json.loads(stored) == [
        {"name": "sev", "type": "enum", "enum": ["low", "high"], "required": True},
        {"name": "at", "type": "datetime"},
    ]
    assert from_row(_row("x", attributes=stored)) == RelationDef("x", attributes=attributes)


def test_the_index_merges_the_seed_under_the_namespace() -> None:
    override = RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue"))
    ix = index([override, RelationDef("closes", aliases=("shuts",))])
    assert ix.get("fixes") == override
    assert ix.get("closes") is not None and ix.spellings["shuts"] == ("closes", False)
    assert ix.get("blocks") == relations.seed_entry("blocks")
    assert ix.inverse_of("fixes") == "fixed_by" and ix.inverse_of("nothing") == ""
    assert set(ix.relations) == {d.name for d in relations.seed()} | {"closes"}


def test_an_entry_of_a_seed_name_without_relation_fields_takes_the_seeds() -> None:
    ix = index([RelationDef("mentions", status="pending", description="ours", cardinality="many")])
    seed = relations.seed_entry("mentions")
    assert seed is not None
    assert ix.get("mentions") == RelationDef(
        "mentions",
        inverse=seed.inverse,
        authority_class="lead",
        from_types=seed.from_types,
        to_types=seed.to_types,
        status="pending",
        description="ours",
        cardinality="many",
        origin="namespace",
    )


def test_a_tombstoned_seed_name_retires_the_seed_relation() -> None:
    ix = index([RelationDef("backport_of", status="tombstoned")])
    assert normalise(ix, "backports", "item", "item", "a", "b") == Refusal(
        "relation_retired", "relation", "backport_of"
    )


def test_a_namespace_spelling_shadows_the_seeds() -> None:
    ix = index([RelationDef("triggers", aliases=("causes",))])
    assert ix.spellings["causes"] == ("triggers", False)
    assert ix.spellings["caused_by"] == ("caused_by", False)


def test_a_spelling_two_namespace_entries_claim_is_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        ix = index(
            [RelationDef("closes", aliases=("shuts",)), RelationDef("ends", aliases=("shuts",))]
        )
    assert "shuts" not in ix.spellings
    assert ix.spellings["closes"] == ("closes", False) and ix.spellings["ends"] == ("ends", False)
    assert normalise(ix, "shuts", "item", "item", "a", "b") == Refusal(
        "relation_unknown", "relation", "shuts"
    )
    assert [r.message for r in caplog.records] == [
        "relation spelling shuts is claimed by closes and ends; links under it are refused (spellings dropped: 1)"
    ]


def test_an_entry_this_build_cannot_read_refuses_its_name_and_the_seeds_spellings() -> None:
    # A `fixes` row a later build wrote is never read as the seed's `fixes`, and a memory
    # verb does not take a spelling the row may hold.
    ix = index([RelationDef("fixed_by")], unreadable=["fixes", "closes"])
    assert ix.get("fixes") is None and ix.get("blocks") == relations.seed_entry("blocks")
    for spelling in ("fixes", "Fixed by", "closes"):
        assert normalise(ix, spelling, "item", "item", "a", "b") == Refusal(
            "relation_unknown", "relation", spelling
        )
    assert ix.spellings["blocked_by"] == ("blocks", True)


def test_a_namespace_without_relation_verbs_shares_the_seed_index() -> None:
    assert index([]) is SEED and index([RelationDef("closes")]) is not SEED
    assert set(SEED.relations) == {d.name for d in relations.seed()}


def test_the_inverse_spelling_swaps_the_ends() -> None:
    ix = index([RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue"))])
    assert normalise(
        ix, "fixed_by", "item:issue", "item:change", "issue/1", "change/9"
    ) == Normalised("fixes", "change/9", "issue/1", True, ix.relations["fixes"])


def test_a_forward_spelling_stated_against_the_direction_is_swapped() -> None:
    ix = index([RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue"))])
    n = normalise(ix, "Fixes", "item:issue", "item:change", "issue/1", "change/9")
    assert isinstance(n, Normalised)
    assert (n.from_address, n.to_address, n.swapped) == ("change/9", "issue/1", True)
    # An end of unknown kind fits either way, so the link stays as stated.
    n = normalise(ix, "fixes", "item", "item", "a", "b")
    assert isinstance(n, Normalised) and not n.swapped


def test_an_alias_resolves_to_its_relation() -> None:
    n = normalise(SEED, "related to", "item:page", "item:issue", "a", "b")
    assert isinstance(n, Normalised) and (n.relation, n.swapped) == ("references", False)


def test_an_unknown_or_pending_spelling_is_unknown() -> None:
    assert normalise(SEED, "frobnicates", "item", "item", "a", "b") == Refusal(
        "relation_unknown", "relation", "frobnicates"
    )
    pending = index([RelationDef("closes", status="pending")])
    assert normalise(pending, "closes", "item", "item", "a", "b") == Refusal(
        "relation_unknown", "relation", "closes"
    )


def test_equal_ends_are_a_self_link() -> None:
    assert normalise(SEED, "blocks", "item", "item", "a", "a") == Refusal("self_link", "to", "a")


def test_an_end_outside_the_relations_types_is_refused() -> None:
    assert normalise(
        SEED, "parent_of", "item:issue", "entity:error_code", "i/1", "entity:error_code/62"
    ) == Refusal("endpoint_type", "to", "entity:error_code")
    n = normalise(SEED, "mentions", "item:page", "entity:person", "p/1", "entity:person/ada")
    assert isinstance(n, Normalised) and n.relation == "mentions"


def test_an_item_of_unknown_kind_passes_an_item_kind_list_but_not_an_entity_one() -> None:
    ix = index([RelationDef("closes", from_types=("item:issue",), to_types=("entity:person",))])
    assert isinstance(normalise(ix, "closes", "item", "entity:person", "a", "b"), Normalised)
    assert normalise(ix, "closes", "item:issue", "item", "a", "b") == Refusal(
        "endpoint_type", "to", "item"
    )
    assert normalise(ix, "closes", "entity:person", "entity:person", "a", "b") == Refusal(
        "endpoint_type", "from", "entity:person"
    )


_TYPED = RelationDef(
    "rates",
    attributes=(
        AttributeDef("label", "keyword"),
        AttributeDef("level", "enum", ("low", "high")),
        AttributeDef("score", "number"),
        AttributeDef("at", "datetime"),
        AttributeDef("open", "boolean"),
        AttributeDef("ref", "address"),
        AttributeDef("owner", "keyword", required=True),
    ),
)


@pytest.mark.parametrize(
    ("name", "value", "text"),
    [
        ("label", "  urgent ", "urgent"),
        ("level", "high", "high"),
        ("score", 3, "3"),
        ("score", 3.0, "3"),
        ("score", "-12", "-12"),
        ("score", 0.25, "0.25"),
        ("score", "1e3", "1000"),
        ("at", "2026-03-04T05:06:07.891234+02:00", "2026-03-04T03:06:07.891Z"),
        ("at", datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC), "2026-03-04T05:06:07.000Z"),
        (
            "at",
            datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=-1))),
            "2026-03-04T06:06:07.000Z",
        ),
        ("at", "2026-03-04", "2026-03-04T00:00:00.000Z"),
        ("open", True, "true"),
        ("open", " FALSE ", "false"),
        ("ref", " https://example.com/x ", "https://example.com/x"),
    ],
)
def test_each_attribute_type_parses_to_canonical_text(name: str, value: object, text: str) -> None:
    assert check_attributes(_TYPED, {name: value, "owner": "ops"}) == {name: text, "owner": "ops"}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("label", "   "),
        ("label", 7),
        ("label", "x" * 513),
        ("level", "medium"),
        ("score", True),
        ("score", "abc"),
        ("score", float("nan")),
        ("score", "inf"),
        ("at", "yesterday"),
        ("at", 1700000000),
        ("open", "yes"),
        ("ref", "x" * 2049),
    ],
)
def test_a_value_not_of_its_type_is_refused(name: str, value: object) -> None:
    refused = check_attributes(_TYPED, {name: value, "owner": "ops"})
    assert isinstance(refused, Refusal) and (refused.reason, refused.field) == (
        "attribute_type",
        f"attributes.{name}",
    )


def test_an_undeclared_or_missing_attribute_is_refused() -> None:
    assert check_attributes(_TYPED, {"colour": "red", "owner": "ops"}) == Refusal(
        "attribute_unknown", "attributes.colour", "colour"
    )
    assert check_attributes(_TYPED, {"label": "x"}) == Refusal(
        "attribute_missing", "attributes.owner", "owner"
    )


@pytest.mark.parametrize(
    ("authority_class", "policy_matched", "basis", "ceiling", "settled"),
    [
        ("lead", True, "declared", "", "lead"),
        ("", True, "stated", "", "strong"),
        ("strong", False, "declared", "", "strong"),
        ("strong", False, "stated", "", "lead"),
        ("strong", True, "declared", "lead", "lead"),
    ],
)
def test_the_authority_settles_by_ceiling_class_policy_and_basis(
    authority_class: str, policy_matched: bool, basis: str, ceiling: str, settled: str
) -> None:
    rel = RelationDef("fixes", authority_class=authority_class)
    assert (
        settle_authority(rel, policy_matched=policy_matched, basis=basis, ceiling=ceiling)
        == settled
    )  # type: ignore[arg-type]
