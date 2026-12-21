"""The relation registry: what a namespace's `relation_verb` entries say about links, over
the seed vocabulary Loom ships (`relation_seed.SEED`).

A relation has an inverse (its name read from the other end), an optional canonical
direction, an authority class, the endpoint types allowed at each end, typed attributes
and upstream spellings (aliases). A namespace entry of a seed name replaces the seed
entry; one whose relation fields are all at their defaults (a memory verb registered
under a seed name) takes the seed's fields with its own status, description and
cardinality. Memory verbs ignore the relation fields.

Pure: `server/identity/app/namespace_ontology.py` reads the rows, and link writers and
readers call `normalise`, `check_attributes` and `settle_authority` over the index it
builds (docs/architecture/links.md#relation-registry).
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache
from typing import Any, Final, Literal

from server.core.datetimes import iso_utc_ms

log = logging.getLogger(__name__)

# schemas/migrations/283_relation_registry.sql: a relation field is stored only once every
# live replica runs it.
RELATION_REGISTRY_MIGRATION: Final = 283

# A relation's name, inverse or alias, and an attribute's name.
NAME_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
# An endpoint type: item, item:<kind>, entity or entity:<kind>.
ENDPOINT_RE: Final = re.compile(r"(item|entity)(:[a-z][a-z0-9_]{0,63})?")
# not a setting: the wire contract of from_types and to_types, each
TYPES_MAX: Final = 16
# not a setting: the wire contract of aliases
ALIASES_MAX: Final = 16
# not a setting: the wire contract of an enum attribute's values
ENUM_VALUES_MAX: Final = 32
ENUM_VALUE_CHARS: Final = 64
KEYWORD_CHARS: Final = 512
ADDRESS_CHARS: Final = 2_048
AUTHORITY_CLASSES: Final = ("", "strong", "lead")
ATTRIBUTE_TYPES: Final = ("keyword", "enum", "number", "datetime", "boolean", "address")
Origin = Literal["seed", "namespace"]

# What NAME_RE takes, in the words of a refusal.
NAME_RULE: Final = (
    "lower-case letters, digits and underscores, starting with a letter, at most 64 characters"
)
_INT_RE = re.compile(r"[+-]?[0-9]{1,30}")


@dataclass(frozen=True, slots=True)
class AttributeDef:
    name: str
    type: str
    enum: tuple[str, ...] = ()
    required: bool = False


@dataclass(frozen=True, slots=True)
class RelationDef:
    name: str
    inverse: str = ""
    # (from type, to type); None states no direction
    direction: tuple[str, str] | None = None
    authority_class: str = ""
    # endpoint types allowed at each end, in the order registered; () allows any
    from_types: tuple[str, ...] = ()
    to_types: tuple[str, ...] = ()
    attributes: tuple[AttributeDef, ...] = ()
    aliases: tuple[str, ...] = ()
    cardinality: str = ""
    # accepted | pending | tombstoned
    status: str = "accepted"
    origin: Origin = "namespace"
    description: str = ""
    # A memory verb's field like `cardinality`, outside the relation fields: A r B and B r
    # C imply A r C when a closure walk follows the relation.
    transitive: bool = False

    def has_relation_fields(self) -> bool:
        """Any of the seven relation fields away from its default."""
        return bool(
            self.inverse
            or self.direction
            or self.authority_class
            or self.from_types
            or self.to_types
            or self.attributes
            or self.aliases
        )

    def spellings(self) -> tuple[tuple[str, bool], ...]:
        """(spelling, is_inverse) for the name, the inverse unless the relation is its own,
        and each alias."""
        own = [(self.name, False)]
        if self.inverse and self.inverse != self.name:
            own.append((self.inverse, True))
        own.extend((a, False) for a in self.aliases)
        return tuple(own)


@dataclass(frozen=True, slots=True)
class Refusal:
    # relation_unknown | relation_retired | endpoint_type | self_link | attribute_unknown |
    # attribute_type | attribute_missing | relation_name | relation_endpoint |
    # relation_direction | relation_attribute | relation_attributes_max |
    # relation_alias_conflict
    reason: str
    # the request path, such as "aliases[1]"
    field: str = ""
    # the value refused, or what is wrong with it
    detail: str = ""
    # relation_alias_conflict: the relation that already holds the spelling
    other: str = ""


@dataclass(frozen=True, slots=True)
class Normalised:
    relation: str
    from_address: str
    to_address: str
    swapped: bool
    definition: RelationDef


@dataclass(frozen=True, slots=True)
class RelationIndex:
    # by name, seed merged under the namespace's entries, every status
    relations: Mapping[str, RelationDef]
    # fold(spelling) -> (name, is_inverse); a spelling two namespace entries claim, or one
    # an entry this build cannot read may hold, is absent
    spellings: Mapping[str, tuple[str, bool]]

    def get(self, name: str) -> RelationDef | None:
        return self.relations.get(name)

    def inverse_of(self, name: str) -> str:
        """The relation's inverse; '' when it has none or is not registered."""
        rel = self.relations.get(name)
        return rel.inverse if rel else ""


@cache
def seed() -> tuple[RelationDef, ...]:
    """The vocabulary every namespace starts from."""
    # Imported on first use: relation_seed imports RelationDef from this module.
    from server.identity.domain.relation_seed import SEED

    return SEED


@cache
def _seed_by_name() -> Mapping[str, RelationDef]:
    return {d.name: d for d in seed()}


def seed_entry(name: str) -> RelationDef | None:
    """The seed relation of the name, or None."""
    return _seed_by_name().get(name)


def fold(spelling: str) -> str:
    """The form spellings are matched in: an upstream "Fixed by" or "fixed-by" is
    `fixed_by`."""
    return re.sub(r"[\s\-]+", "_", spelling.strip().casefold())


def split_direction(text: str) -> tuple[str, str] | None:
    """'' is None; '<from type>-><to type>' is the pair. Text without the arrow keeps an
    empty second end, which `check_definition` refuses."""
    if not text:
        return None
    head, _, tail = text.partition("->")
    return head, tail


def direction_text(direction: tuple[str, str] | None) -> str:
    """The stored form of a direction: '' for none."""
    if direction is None:
        return ""
    return f"{direction[0]}->{direction[1]}" if direction[1] else direction[0]


def allowed(end: str, types: Iterable[str]) -> bool:
    """Whether an endpoint token passes a type list: an empty list, the token listed, its
    class (`item` or `entity`) listed, or an `item` end of unknown kind against a list
    naming some item kind. An entity end never passes an item-only list."""
    types = tuple(types)
    if not types or end in types or end.partition(":")[0] in types:
        return True
    return end == "item" and any(t.startswith("item:") for t in types)


def check_definition(
    rel: RelationDef, others: RelationIndex, *, attributes_max: int | None
) -> Refusal | None:
    """The first refusal of a registration, or None. The entry is checked as the index
    serves it (`inherited`), and only when that has relation fields, so a memory verb (a
    stemmed or long name, or one that another relation spells) keeps registering as it
    did. `attributes_max` None leaves the attribute count unchecked, for a call that keeps
    the stored or seed attributes: a limit lowered since never blocks a retire or an edit
    of another field."""
    rel = inherited(rel)
    if not rel.has_relation_fields():
        return None
    if not NAME_RE.fullmatch(rel.name):
        return Refusal("relation_name", "name", rel.name)
    for field, types in (("from_types", rel.from_types), ("to_types", rel.to_types)):
        for i, t in enumerate(types):
            if not ENDPOINT_RE.fullmatch(t):
                return Refusal("relation_endpoint", f"{field}[{i}]", t)
    if rel.direction is not None:
        start, end = rel.direction
        if not (
            ENDPOINT_RE.fullmatch(start)
            and ENDPOINT_RE.fullmatch(end)
            and allowed(start, rel.from_types)
            and allowed(end, rel.to_types)
        ):
            return Refusal("relation_direction", "direction", direction_text(rel.direction))
    if rel.inverse and not NAME_RE.fullmatch(rel.inverse):
        return Refusal("relation_name", "inverse", rel.inverse)
    for i, alias in enumerate(rel.aliases):
        if not NAME_RE.fullmatch(alias):
            return Refusal("relation_name", f"aliases[{i}]", alias)
    if refused := _check_attribute_defs(rel.attributes):
        return refused
    if attributes_max is not None and len(rel.attributes) > attributes_max:
        return Refusal("relation_attributes_max", "attributes", str(len(rel.attributes)))
    return _alias_conflict(rel, others)


def _check_attribute_defs(attributes: tuple[AttributeDef, ...]) -> Refusal | None:
    seen: set[str] = set()
    for i, a in enumerate(attributes):
        at = f"attributes[{i}]"
        if not NAME_RE.fullmatch(a.name):
            detail = f"is not an attribute name ({NAME_RULE}): {a.name}"
            return Refusal("relation_attribute", f"{at}.name", detail)
        if a.name in seen:
            return Refusal("relation_attribute", f"{at}.name", f"repeats the attribute {a.name}")
        seen.add(a.name)
        if a.type not in ATTRIBUTE_TYPES:
            detail = f"is not one of {', '.join(ATTRIBUTE_TYPES)}: {a.type}"
            return Refusal("relation_attribute", f"{at}.type", detail)
        if a.type == "enum" and not a.enum:
            return Refusal("relation_attribute", f"{at}.enum", "is empty; an enum lists its values")
        if a.type != "enum" and a.enum:
            detail = f"lists values for a {a.type} attribute; only an enum takes values"
            return Refusal("relation_attribute", f"{at}.enum", detail)
        if len(a.enum) > ENUM_VALUES_MAX:
            detail = f"lists {len(a.enum)} values, more than {ENUM_VALUES_MAX}"
            return Refusal("relation_attribute", f"{at}.enum", detail)
        for j, value in enumerate(a.enum):
            if not 1 <= len(value) <= ENUM_VALUE_CHARS:
                detail = f"is not 1 to {ENUM_VALUE_CHARS} characters: {value[:ENUM_VALUE_CHARS]}"
                return Refusal("relation_attribute", f"{at}.enum[{j}]", detail)
    return None


def _alias_conflict(rel: RelationDef, others: RelationIndex) -> Refusal | None:
    """A spelling of `rel` that another relation of any status already spells, the seed's
    included, or an alias that is `rel`'s own inverse. A memory verb is no other: its name
    yields to the relations that spell it (`index`)."""
    fields = {fold(rel.name): "name"}
    if rel.inverse and rel.inverse != rel.name:
        fields[fold(rel.inverse)] = "inverse"
    for i, alias in enumerate(rel.aliases):
        at = fields.setdefault(fold(alias), f"aliases[{i}]")
        if at == "inverse":
            return Refusal("relation_alias_conflict", f"aliases[{i}]", alias, rel.name)
    for other in others.relations.values():
        if other.name == rel.name or not other.has_relation_fields():
            continue
        for spelling, _inverse in other.spellings():
            if (claimed := fields.get(fold(spelling))) is not None:
                return Refusal("relation_alias_conflict", claimed, spelling, other.name)
    return None


def from_row(row: Mapping[str, Any]) -> RelationDef | None:
    """A stored `relation_verb` row as a definition; None for a row this build cannot
    parse (a later build's format), whose name the caller hands `index` as unreadable, so
    links under it are refused `relation_unknown`."""
    try:
        attributes = tuple(_attribute_of(a) for a in json.loads(row.get("attributes") or "[]"))
        direction = split_direction(str(row.get("direction") or ""))
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    authority = str(row.get("authority_class") or "")
    if authority not in AUTHORITY_CLASSES or (
        direction is not None and not all(ENDPOINT_RE.fullmatch(t) for t in direction)
    ):
        return None
    return RelationDef(
        name=str(row["name"]),
        inverse=str(row.get("inverse") or ""),
        direction=direction,
        authority_class=authority,
        from_types=tuple(row.get("from_types") or ()),
        to_types=tuple(row.get("to_types") or ()),
        attributes=attributes,
        aliases=tuple(row.get("aliases") or ()),
        cardinality=str(row.get("cardinality") or ""),
        status=str(row.get("status") or "accepted"),
        description=str(row.get("description") or ""),
        transitive=bool(row.get("transitive")),
    )


def _attribute_of(raw: Mapping[str, Any]) -> AttributeDef:
    kind = str(raw["type"])
    if kind not in ATTRIBUTE_TYPES:
        raise ValueError(kind)
    return AttributeDef(
        name=str(raw["name"]),
        type=kind,
        enum=tuple(str(v) for v in raw.get("enum") or ()),
        required=bool(raw.get("required", False)),
    )


def attributes_json(attributes: Iterable[AttributeDef]) -> str:
    """The stored `attributes` column: `enum` and `required` only where set."""
    return json.dumps(
        [
            {"name": a.name, "type": a.type}
            | ({"enum": list(a.enum)} if a.enum else {})
            | ({"required": True} if a.required else {})
            for a in attributes
        ],
        separators=(",", ":"),
    )


def inherited(entry: RelationDef) -> RelationDef:
    """A namespace entry as the index serves it: one of a seed name with every relation
    field at its default takes the seed's relation fields, keeping its own status,
    description, cardinality and transitive flag."""
    if entry.has_relation_fields():
        return entry
    base = seed_entry(entry.name)
    if base is None:
        return entry
    return replace(
        base,
        status=entry.status,
        description=entry.description,
        cardinality=entry.cardinality,
        transitive=entry.transitive,
        origin="namespace",
    )


def index(
    namespace_rows: Sequence[RelationDef], *, unreadable: Collection[str] = ()
) -> RelationIndex:
    """The seed merged under a namespace's entries. A namespace entry replaces the seed
    entry of its name (`inherited`), and its spellings shadow the seed's; a spelling two
    namespace entries claim (a registration race) is dropped, so links under it are
    refused until an admin removes one claim. A memory verb, an entry with no relation
    fields once inherited, spells only its name, and only where no relation with fields
    spells it, so a memory verb `fixed_by` leaves `fixed_by` the inverse of `fixes`.

    `unreadable` names the entries this build cannot parse (`from_row`). What they say is
    unknown, so each one hides the seed entry of its name, and neither its name nor a
    spelling of that seed entry resolves: a link under one is refused, never read with the
    seed's fields."""
    if not namespace_rows and not unreadable:
        return _seed_index()
    return _merged(namespace_rows, unreadable)


@cache
def _seed_index() -> RelationIndex:
    """The index of every namespace without relation verbs, built once: the snapshot
    cache holds an index per namespace."""
    return _merged((), ())


def _merged(namespace_rows: Sequence[RelationDef], unreadable: Collection[str]) -> RelationIndex:
    relations: dict[str, RelationDef] = {d.name: d for d in seed()}
    refused: set[str] = set()
    for name in unreadable:
        hidden = relations.pop(name, None) or RelationDef(name)
        refused.update(fold(spelling) for spelling, _inverse in hidden.spellings())
    for entry in namespace_rows:
        relations[entry.name] = inherited(entry)
    spellings: dict[str, tuple[str, bool]] = {}
    claimed: dict[str, str] = {}
    dropped: dict[str, tuple[str, str]] = {}
    verbs: list[str] = []
    # Seed spellings first, so a namespace spelling replaces them.
    for rel in sorted(relations.values(), key=lambda d: d.origin != "seed"):
        if not rel.has_relation_fields():
            verbs.append(rel.name)
            continue
        for spelling, inverse in rel.spellings():
            key = fold(spelling)
            if rel.origin == "namespace":
                first = claimed.setdefault(key, rel.name)
                if first != rel.name:
                    dropped.setdefault(key, (first, rel.name))
                    continue
            spellings[key] = (rel.name, inverse)
    refused.update(dropped)
    for key in refused:
        spellings.pop(key, None)
    for name in verbs:
        if (key := fold(name)) not in refused:
            spellings.setdefault(key, (name, False))
    if dropped:
        key, (first, second) = min(dropped.items())
        log.warning(
            "relation spelling %s is claimed by %s and %s; links under it are refused "
            "(spellings dropped: %d)",
            key,
            first,
            second,
            len(dropped),
        )
    return RelationIndex(relations=relations, spellings=spellings)


def normalise(
    ix: RelationIndex,
    spelling: str,
    from_end: str,
    to_end: str,
    from_address: str,
    to_address: str,
) -> Normalised | Refusal:
    """A stated link in its stored form. `from_end` and `to_end` are endpoint tokens:
    `item:<kind>`, `item` when the kind is unknown, or `entity:<kind>`. An inverse
    spelling swaps the ends, and so does a forward spelling whose ends fit the
    relation's direction only reversed."""
    hit = ix.spellings.get(fold(spelling))
    if hit is None:
        return Refusal("relation_unknown", "relation", spelling)
    rel = ix.relations[hit[0]]
    if rel.status == "tombstoned":
        return Refusal("relation_retired", "relation", rel.name)
    if rel.status != "accepted":
        return Refusal("relation_unknown", "relation", spelling)
    swapped = hit[1]
    if not swapped and rel.direction is not None:
        start, end = rel.direction
        swapped = not (allowed(from_end, (start,)) and allowed(to_end, (end,))) and (
            allowed(to_end, (start,)) and allowed(from_end, (end,))
        )
    if swapped:
        from_end, to_end = to_end, from_end
        from_address, to_address = to_address, from_address
    if from_address == to_address:
        return Refusal("self_link", "to", to_address)
    if not allowed(from_end, rel.from_types):
        return Refusal("endpoint_type", "from", from_end)
    if not allowed(to_end, rel.to_types):
        return Refusal("endpoint_type", "to", to_end)
    return Normalised(rel.name, from_address, to_address, swapped, rel)


def check_attributes(rel: RelationDef, attrs: Mapping[str, object]) -> Mapping[str, str] | Refusal:
    """A link's attributes as canonical text by their declared types, or the first
    refusal: `attribute_unknown`, `attribute_type` or `attribute_missing`."""
    declared = {a.name: a for a in rel.attributes}
    out: dict[str, str] = {}
    for name, value in attrs.items():
        attribute = declared.get(name)
        if attribute is None:
            return Refusal("attribute_unknown", f"attributes.{name}", name)
        text = _canonical(attribute, value)
        if text is None:
            return Refusal("attribute_type", f"attributes.{name}", attribute.type)
        out[name] = text
    for attribute in rel.attributes:
        if attribute.required and attribute.name not in out:
            return Refusal("attribute_missing", f"attributes.{attribute.name}", attribute.name)
    return out


def _canonical(attribute: AttributeDef, value: object) -> str | None:
    """`value` as the attribute's canonical text, or None when it is not of its type."""
    match attribute.type:
        case "keyword" | "address":
            bound = KEYWORD_CHARS if attribute.type == "keyword" else ADDRESS_CHARS
            text = value.strip() if isinstance(value, str) else ""
            return text if 1 <= len(text) <= bound else None
        case "enum":
            text = value.strip() if isinstance(value, str) else ""
            return text if text in attribute.enum else None
        case "number":
            return _number(value)
        case "datetime":
            return _datetime(value)
        case "boolean":
            if isinstance(value, bool):
                return "true" if value else "false"
            text = value.strip().lower() if isinstance(value, str) else ""
            return text if text in ("true", "false") else None
    return None


def _number(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and _INT_RE.fullmatch(value.strip()):
        return str(int(value.strip()))
    try:
        number = float(value) if isinstance(value, float | str) else math.nan
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return str(int(number)) if number.is_integer() else repr(number)


def _datetime(value: object) -> str | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    return iso_utc_ms(value) if isinstance(value, datetime) else None


def settle_authority(
    rel: RelationDef, *, policy_matched: bool, basis: str, ceiling: Literal["", "lead"] = ""
) -> Literal["strong", "lead"]:
    """A link's authority: a lead under a `lead` ceiling or a `lead` relation; strong
    when the source's trust policy matched, or for a declared link of a `strong`
    relation; a lead otherwise."""
    if ceiling == "lead" or rel.authority_class == "lead":
        return "lead"
    if policy_matched or (rel.authority_class == "strong" and basis == "declared"):
        return "strong"
    return "lead"
