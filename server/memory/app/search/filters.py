"""The `SearchQuery` fields that decide which rows a search may read."""

from __future__ import annotations

from typing import Any

from server.knowledge.domain.date_range import date_range
from server.memory.api.models_search import MemorySearchFields
from server.memory.app.served_superseded import served_flags


def read_filters(input: MemorySearchFields) -> dict[str, Any]:
    """Keyword arguments for `SearchQuery`, from a search input whose read
    scope is already pinned to the caller."""
    dated = date_range(input.since, input.until)
    return {
        "scope": input.scope,
        "agent": input.agent,
        **served_flags(input),
        "reviewed_only": bool(input.reviewed_only),
        "since": dated.since if dated else None,
        "until": dated.until if dated else None,
        "memory_type": input.memory_type or None,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "session_ids": list(input.session_ids or []),
        "run_id": input.run_id,
        "tags": list(input.tags or []),
        "tags_soft": bool(input.tags_soft),
        "tags_every": bool(input.tags_every),
        "exclude_tags": list(input.exclude_tags or []),
        "category": input.category or "",
        "category_soft": bool(input.category_soft),
    }
