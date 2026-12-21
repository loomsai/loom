"""Tracker item ids, and every form an edge row may name an item by.

An item's id is uuid5 over a fixed Loom namespace and `<family>:<upstream key>`, the key
being the source's stable `upstream_id` where it has one, else `source_id`; no visibility
enters it. A mapped source, the feed's views and the view templates (`loom_item_id`)
derive it so. An edge row names its ends by `source_id` and carries no upstream id, so an
issue or PR end is the id over its `source_id`, and a reader that compares an item row
with an edge end compares every form `end_forms_sql` gives. A team's own views may still
write the older forms, uuid5 over the DNS namespace and `<kind>:<source_id>` with a
`_private` kind for a private row, and an edge row keeps the form its writer emitted. So
a reader binds every form of an item: its row id, the stable id, the `source_id` form,
both older forms, and the forms of each earlier `source_id` a moved item had
(`item_aliases`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Final, Literal
from uuid import NAMESPACE_DNS, UUID, uuid5

from server.tracker.domain.columns import DERIVED_IDS
from server.tracker.domain.contract import uuid5_digest_sql, uuid5_sql

# uuid5(NAMESPACE_URL, "loom:tracker-item"): never NAMESPACE_DNS, so no stable id equals an
# older form
TRACKER_ITEM_NS: Final = UUID("09891ca3-7e00-51e5-a5cc-5cdee0d90e71")

Family = Literal["issue", "change"]
FAMILY_OF_TABLE: Final[dict[str, Family]] = {"github_issues": "issue", "github_prs": "change"}
# each family's edge type, which its older ids are derived from
LEGACY_KIND: Final[dict[Family, str]] = {f: DERIVED_IDS[t] for t, f in FAMILY_OF_TABLE.items()}
# The earlier `source_id`s read per moved item.
EARLIER_MAX: Final = 8  # not a setting: an edges read binds up to 4 + 3 x 8 forms per ref
# The SQL function a team's views derive item ids with (`item_id_function_sql`).
ITEM_ID_FUNCTION: Final = "loom_item_id"


def item_id(family: Family, upstream_key: str) -> UUID:
    return uuid5(TRACKER_ITEM_NS, f"{family}:{upstream_key}")


def item_id_sql(family: Family, key_expr: str) -> str:
    """`item_id` in ClickHouse, over the String expression `key_expr`."""
    return uuid5_sql(f"concat('{family}:', {key_expr})", namespace_hex=TRACKER_ITEM_NS.hex)


def item_id_function_sql() -> str:
    """The one-time SQL function a team's views call for item ids (idempotent):
    `loom_item_id(family, key)` is `item_id(family, key)`."""
    body = uuid5_sql("concat(family, ':', key)", namespace_hex=TRACKER_ITEM_NS.hex)
    return f"CREATE FUNCTION IF NOT EXISTS {ITEM_ID_FUNCTION} AS (family, key) -> {body};"


def edge_type_sql(type_expr: str) -> str:
    """An edge type without a `_private` suffix: a team's own views may still write the
    private issue and PR types, which name the same items as the public ones."""
    return f"replaceRegexpOne({type_expr}, '_private$', '')"


def end_id_sql(
    type_expr: str,
    ref_expr: str,
    *,
    item: Callable[[Family, str], str] = item_id_sql,
    other: Callable[[str], str] = uuid5_sql,
) -> str:
    """An edge end's id from its type and its `source_id`: `item`, the id over `source_id`,
    for an issue or PR type, with or without the `_private` suffix, and `other`, the older
    formula over `<type>:<source_id>`, for every other type. A view template passes the
    SQL functions a team's views call for the two."""
    base = edge_type_sql(type_expr)
    items = "".join(
        f"{base} = '{kind}', {item(family, ref_expr)}, " for family, kind in LEGACY_KIND.items()
    )
    name = f"concat({type_expr}, ':', {ref_expr})"
    return f"multiIf({items}{other(name)})"


def _source_form_sql(table: str, *, upstream: bool) -> str | None:
    """The id over `source_id` of a row of `table`, where it may differ from the row's
    `id`: an issue or PR table whose ids may follow `upstream_id`."""
    family = FAMILY_OF_TABLE.get(table)
    if family is None or not upstream:
        return None
    return item_id_sql(family, "source_id")


def end_forms_sql(table: str, *, upstream: bool) -> str:
    """The edge-end forms a row of `table` answers to, an `Array(UUID)` expression: its
    `id`, and the id over its `source_id` for an issue or PR table whose ids may follow
    `upstream_id` (`upstream`)."""
    form = _source_form_sql(table, upstream=upstream)
    return "[id]" if form is None else f"arrayDistinct([id, {form}])"


def end_in_sql(table: str, subquery: str, *, upstream: bool) -> str:
    """Whether a row of `table` is an edge end among the ids `subquery` selects, over the
    forms `end_forms_sql` gives. The forms share one `IN`: ClickHouse may build the set of
    each `IN` over the same subquery apart, running the subquery once per form."""
    form = _source_form_sql(table, upstream=upstream)
    if form is None:
        return f"id IN ({subquery})"
    return f"arrayExists(form -> form IN ({subquery}), [id, {form}])"


def legacy_id(kind: str, source_id: str) -> UUID:
    """The older id of an item of edge type `kind`: `core_incident` and `support_case`
    ids have no other form."""
    return uuid5(NAMESPACE_DNS, f"{kind}:{source_id}")


def legacy_ids(family: Family, source_id: str) -> tuple[UUID, UUID]:
    """The older public and private ids of an item."""
    kind = LEGACY_KIND[family]
    return legacy_id(kind, source_id), legacy_id(f"{kind}_private", source_id)


def forms_sql(sid_expr: str) -> str:
    """An `Array(UUID)` expression of the stable and both older ids of `sid_expr` in each
    family: the forms an edge row may name an item by that once had that `source_id`. Each
    name is hashed once and turned into a UUID by one lambda: six `uuid5_sql`s spell the
    digest out 30 times, and a statement over them takes twice as long to run."""
    names = [
        f"concat(unhex('{namespace.hex}'), '{prefix}', {sid_expr})"
        for family in ("issue", "change")
        for namespace, prefix in (
            (TRACKER_ITEM_NS, f"{family}:"),
            (NAMESPACE_DNS, f"{LEGACY_KIND[family]}:"),
            (NAMESPACE_DNS, f"{LEGACY_KIND[family]}_private:"),
        )
    ]
    return f"arrayMap(h -> {uuid5_digest_sql('h')}, arrayMap(n -> SHA1(n), [{', '.join(names)}]))"


def id_forms(
    family: Family,
    *,
    row_id: UUID | None,
    upstream_key: str,
    source_id: str,
    earlier: Sequence[str] = (),
) -> frozenset[UUID]:
    """Every id an edge row may name the item by: its row id, the stable id, the `source_id`
    form, both older forms, and those of the first `EARLIER_MAX` of `earlier`."""
    out = {
        item_id(family, upstream_key or source_id),
        item_id(family, source_id),
        *legacy_ids(family, source_id),
    }
    if row_id is not None:
        out.add(row_id)
    for e in earlier[:EARLIER_MAX]:
        out |= {item_id(family, e), *legacy_ids(family, e)}
    return frozenset(out)


__all__ = [
    "EARLIER_MAX",
    "FAMILY_OF_TABLE",
    "ITEM_ID_FUNCTION",
    "LEGACY_KIND",
    "TRACKER_ITEM_NS",
    "Family",
    "edge_type_sql",
    "end_forms_sql",
    "end_id_sql",
    "end_in_sql",
    "forms_sql",
    "id_forms",
    "item_id",
    "item_id_function_sql",
    "item_id_sql",
    "legacy_id",
    "legacy_ids",
]
