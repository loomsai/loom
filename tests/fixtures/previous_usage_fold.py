"""The ALTER UPDATE of `loom.memory`'s counters that the previous build's usage fold
sends where lightweight updates are off. This build's fold writes no `loom.memory` row,
but a pre-copy can run beside a previous build during a rolling upgrade, so the
authority mover still lets that mutation through (`authority_mover.COUNTERS_ONLY`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

_PICK = (
    "transform((org, namespace, toString(memory_id)), "
    "{{keys:Array(Tuple(String, String, String))}}, {{{name}:Array({type})}}, to{type}(0))"
)
_EVIDENCE = _PICK.format(name="evs", type="UInt32")
_RECALL = _PICK.format(name="rcls", type="UInt32")
_RECALLED = _PICK.format(name="lras", type="DateTime")
FOLD_ALTER = (
    f"ALTER TABLE loom.memory UPDATE evidence_count = greatest(evidence_count, {_EVIDENCE}), "
    f"recall_count = greatest(recall_count, {_RECALL}), "
    f"last_recalled_at = multiIf({_RECALLED} = toDateTime(0), last_recalled_at, "
    f"last_recalled_at IS NULL, {_RECALLED}, greatest(last_recalled_at, {_RECALLED})) "
    "WHERE (org, namespace) IN {pairs:Array(Tuple(String, String))} "
    "AND memory_id IN {ids:Array(UUID)} "
    "AND (org, namespace, toString(memory_id)) IN {keys:Array(Tuple(String, String, String))} "
    "AND tombstoned_at IS NULL SETTINGS mutations_sync = 0"
)


def fold_alter(
    org: str, namespace: str, memory_id: str, *, evidence: int, recall: int, recalled: datetime
) -> tuple[str, dict[str, Any]]:
    """The statement and its parameters for one memory's counters."""
    return FOLD_ALTER, {
        "pairs": [(org, namespace)],
        "ids": [memory_id],
        "keys": [(org, namespace, memory_id)],
        "evs": [evidence],
        "rcls": [recall],
        "lras": [recalled],
    }
