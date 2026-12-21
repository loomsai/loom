"""The structural edges a kind record op writes from its row to the keys it rests on
(`depends_on`, `derived_from`): the keys it takes, the edge writes and the refusal when
some failed, shared by every record op; and the edge input an experiment's evidence edges
are built from."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from server.core.ch_errors import is_connection_failure
from server.core.errors import DependsOnNotLinkedError, LoomServerError, ValidationError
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
    tombstone: bool = False,
) -> MemoryLinkInput:
    """A record op's edge, with the call as its evidence; with `tombstone`, its removal."""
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
        tombstone=tombstone,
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


def write_status(e: BaseException) -> int:
    """The status a write that failed once the record was written (an edge, a decision's
    supersede) answers under: a server error's own, 503 when ClickHouse did not answer or
    timed out, else 500; never a 4xx, which would read as the request's fault."""
    if isinstance(e, LoomServerError) and e.status_code >= 500:
        return e.status_code
    if isinstance(e, TimeoutError) or is_connection_failure(e):
        return 503
    return 500


def not_linked(
    failed: dict[str, BaseException],
    key: str,
    record_id: str,
    *,
    kind: str,
    op: str,
    fields: str = "depends_on",
    sentence: str = "",
    **detail: Any,
) -> DependsOnNotLinkedError:
    """The refusal of a `kind` recorded by `op` whose edges to the `fields` keys in
    `failed` were not written. `sentence` ends the message and `detail` adds to the answer
    (a decision's resting documents)."""
    return DependsOnNotLinkedError(
        f"{kind} {key} is recorded; the edges to these {fields} keys were not written: "
        f"call {op} again with the same fields, which restates the {kind} and writes "
        f"them, or add them with memory.link{sentence}",
        status=max(write_status(e) for e in failed.values()),
        memory_key=key,
        record_id=record_id,
        depends_on_failed=list(failed),
        **detail,
    )
