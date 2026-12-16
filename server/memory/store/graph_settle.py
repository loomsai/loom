"""The reads that settle a single-valued relation after a memory row stops holding its
facts or holds them again: the facts the rows link, and every stored observation of
the relations among them."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from server.core.repo_base import query_all_sliced

# The facts the rows {ids} link at any of their values, by the link table's sort key
# (org, namespace, memory_id): a row with no link reads an empty key range.
LINKED_FACTS_SQL = """
    SELECT DISTINCT subject, relation, object
    FROM loom.entity_triple_rows
    WHERE org = {org:String} AND namespace = {ns:String}
      AND memory_id IN {ids:Array(UUID)}
    SETTINGS select_sequential_consistency = 1
"""

# Every stored observation of the relations {relations}. On the fly: the close a newer
# value's write made may still be a pending mutation, and read as open it would pass
# for a current value.
RELATION_ROWS_SQL = """
    SELECT subject, relation, object, valid_from, valid_to, invalid_at, seen_at
    FROM loom.entity_triples
    WHERE org = {org:String} AND namespace = {ns:String}
      AND (subject, relation) IN {relations:Array(Tuple(String, String))}
    SETTINGS select_sequential_consistency = 1, apply_mutations_on_fly = 1
"""


async def linked_facts(
    org: str, namespace: str, ids: Sequence[str], *, ch: Any
) -> list[tuple[str, str, str]]:
    """The (subject, relation, object) facts the `loom.memory` rows `ids` link. The ids
    are bound a parameter's worth at a time: a burst of retirements names thousands."""
    rows = await query_all_sliced(
        ch, LINKED_FACTS_SQL, {"org": org, "ns": namespace, "ids": list(ids)}, "ids"
    )
    # DISTINCT holds within a slice only.
    return sorted({(str(r["subject"]), str(r["relation"]), str(r["object"])) for r in rows})


async def relation_rows(
    org: str, namespace: str, relations: Sequence[tuple[str, str]], *, ch: Any
) -> list[Mapping[str, Any]]:
    """Every observation of the (subject, relation) pairs `relations`, with its
    interval, its close stamp and when it was seen. The pairs are bound a parameter's
    worth at a time, as the ids of `linked_facts` are."""
    return list(
        await query_all_sliced(
            ch,
            RELATION_ROWS_SQL,
            {"org": org, "ns": namespace, "relations": list(relations)},
            "relations",
        )
    )
