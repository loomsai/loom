"""The structural edges a kind record op writes from its row to the keys it rests on
(`depends_on`, `derived_from`): the keys it takes and the edge writes, shared by every
record op."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from server.core.errors import ValidationError
from server.memory.api.models_graph import MemoryLinkInput

log = logging.getLogger(__name__)

# not a setting: the longest edge key a record op takes
DEPENDS_ON_KEY_CHARS = 1024


def edge_keys(raw: Sequence[str], key: str, *, field: str) -> list[str]:
    """The keys of `field` stripped and each once; an empty or over-long key, or the
    record's own, refuses the call before anything is written."""
    keys = list(dict.fromkeys(k.strip() for k in raw))
    bad = [k for k in keys if not k or len(k) > DEPENDS_ON_KEY_CHARS or k == key]
    if bad:
        raise ValidationError(
            f"{field} takes memory keys of other memories, each 1 to "
            f"{DEPENDS_ON_KEY_CHARS} characters; nothing was written",
            reason="field_invalid",
            field=field,
            keys=bad,
        )
    return keys


def edge_input(
    org: str,
    namespace: str,
    *,
    from_key: str,
    to_key: str,
    relation: str,
    explanation: str,
    evidence: list[str],
    confidence: float,
    run_id: str,
) -> MemoryLinkInput:
    """A record op's edge, with the call as its evidence."""
    return MemoryLinkInput(
        org=org,
        namespace=namespace,
        from_key=from_key,
        to_key=to_key,
        relation=relation,
        explanation=explanation,
        evidence=evidence,
        confidence=confidence,
        run_id=run_id,
    )


async def link_structural(
    org: str,
    namespace: str,
    key: str,
    keys: Sequence[str],
    relation: str,
    *,
    op: str,
    explanation: Callable[[str], str],
    evidence: list[str],
    confidence: float,
    run_id: str,
    live: Mapping[tuple[str, str], Mapping[str, Any]],
) -> dict[str, BaseException]:
    """Write a `relation` edge from `key` to each of `keys`, explained by
    `explanation(<to key>)`; the failed ones, each with its error, logged under `op`. An
    edge in `live` (the live stored edges out of `key` by `(to_key, relation)`, never a
    removed one) keeps when it was declared, as a re-link of it through `memory.link` does."""
    from server.memory.app.ops import edge_author, edge_row, link_edge

    author = edge_author()
    failed: dict[str, BaseException] = {}
    for to_key in keys:
        link = edge_input(
            org,
            namespace,
            from_key=key,
            to_key=to_key,
            relation=relation,
            explanation=explanation(to_key),
            evidence=evidence,
            confidence=confidence,
            run_id=run_id,
        )
        row = edge_row(link, key, to_key, relation, author)
        if (edge := live.get((to_key, relation))) is not None:
            row["declared_at"] = edge["declared_at"]
        try:
            await link_edge(row)
        except Exception as e:  # noqa: BLE001 — every key is tried; the call fails after
            log.warning("%s: edge %s -%s-> %s failed: %s", op, key, relation, to_key, e)
            failed[to_key] = e
    return failed
