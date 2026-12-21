"""The relations every namespace starts from. A namespace overrides one by registering its
name, or retires it by registering it `tombstoned`. Each passes the validator a
registration does (`tests/unit/test_relation_seed.py`). `related_to` and `backports` are
the spellings tracker rows store, so those rows read under `references` and
`backport_of`."""

from __future__ import annotations

from typing import Final

from server.identity.domain.relations import RelationDef

_ITEM = ("item",)

SEED: Final[tuple[RelationDef, ...]] = (
    RelationDef(
        "references",
        inverse="referenced_by",
        from_types=_ITEM,
        aliases=("related_to",),
        origin="seed",
        description="The item names or cites the other item or entity.",
    ),
    RelationDef(
        "duplicate_of",
        inverse="duplicated_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item repeats the other item, which is the one kept.",
    ),
    RelationDef(
        "parent_of",
        inverse="child_of",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item contains the other item as a part.",
    ),
    RelationDef(
        "blocks",
        inverse="blocked_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The other item cannot finish before this one.",
    ),
    RelationDef(
        "fixes",
        inverse="fixed_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item, such as a change, resolves the other item, such as an issue.",
    ),
    RelationDef(
        "reverts",
        inverse="reverted_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item undoes the other item.",
    ),
    RelationDef(
        "backport_of",
        inverse="backported_as",
        from_types=_ITEM,
        to_types=_ITEM,
        aliases=("backports",),
        origin="seed",
        description="The item carries the other item's change to an older line.",
    ),
    RelationDef(
        "caused_by",
        inverse="causes",
        origin="seed",
        description="The item or entity happened because of the other one.",
    ),
    RelationDef(
        "mentions",
        inverse="mentioned_by",
        authority_class="lead",
        from_types=_ITEM,
        to_types=("item", "entity"),
        origin="seed",
        description="The item's text names the other item or entity in passing.",
    ),
    RelationDef(
        "member_of",
        inverse="has_member",
        origin="seed",
        description="The item or entity belongs to the other one, such as a team or a set.",
    ),
    RelationDef(
        "moved_to",
        inverse="moved_from",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item now lives at the other item's address.",
    ),
)
