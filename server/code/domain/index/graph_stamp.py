"""The index state a payload derived from the graph rows answers to, as one digest a
cache key carries (`CommitCache` parts): a compiler tier landing, or a name-table repair,
at the same indexed commit is a new stamp, so the payload is built again."""

from __future__ import annotations

import hashlib
import json

from server.code.domain.index.compiler_tiers import WATERMARK_KEYS
from server.code.domain.index.state import NAME_TABLE_KEY, IndexState

# The rows the graph answers to: the indexed head, each compiler tier's watermark and the
# name table's repair row. `state_generation` would be correct too, but it moves on every
# ingest pass, so a cache keyed by it would almost never hit.
STAMP_KEYS: tuple[str, ...] = ("git_head", *WATERMARK_KEYS, NAME_TABLE_KEY)


def graph_stamp(state: IndexState) -> str:
    """A digest of the STAMP_KEYS rows of `state` (`CodeRepo.all_state`), each with its
    value, detail and update time. A caller puts it in the CommitCache `parts`, reads it
    again after the build, and calls `degradations.unkeepable()` when it moved, so
    `get_or_build` serves the payload without storing it."""
    rows = [
        (
            key,
            str(entry.get("value") or ""),
            str(entry.get("detail") or ""),
            str(entry.get("updated_at") or ""),
        )
        for key in STAMP_KEYS
        if (entry := state.get(key))
    ]
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()[:32]
