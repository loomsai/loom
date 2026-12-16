"""The stale signal of a knowledge hit, for the metadata a retriever returns with it."""

from __future__ import annotations

from typing import Any

from loom.knowledge import SearchHit

STALE_FIELDS = ("code_state", "stale_note", "use_guidance")


def stale_signal(hit: SearchHit) -> dict[str, Any]:
    """The hit's `code_state`, `stale_note` and `use_guidance`, each only when the hit
    carries it: a section that tracks no code has no `code_state`, and a fresh one no
    `stale_note`."""
    return {name: value for name in STALE_FIELDS if (value := getattr(hit, name))}
