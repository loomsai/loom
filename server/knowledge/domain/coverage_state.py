"""How current a source's copy is, as a read's coverage and the catalogue card name it
(`sync_health.source_health`). Pure: no I/O.

A source assigned to a worker is judged by its worker's turns, and its administrator's
pause is the assignment's; every other source by Loom's own turns. An upstream budget
pause counts only where the caller read it (`budget_paused_until`): a search never reads
the budget store, and the card shows the pause as the source's `rate`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.knowledge.domain.assigned_source import AssignedSourceRefused, assigned_config
from server.knowledge.domain.sources import KnowledgeSource, is_assigned
from server.knowledge.domain.sync_health import SourceHealth, source_health


def source_state(
    src: KnowledgeSource,
    detail: dict[str, Any] | None,
    *,
    now: datetime,
    sync_interval_s: int,
    age_factor: float,
    budget_paused_until: datetime | None = None,
) -> SourceHealth:
    """`src`'s health at `now` from its stored sync state `detail` (None when it has none
    or it could not be read) and the pause of its upstream budget the caller read, its
    bound the sync interval times `age_factor` (`knowledge_source_age_objective_factor`)."""
    return source_health(
        detail,
        schedule="worker" if is_assigned(src) else "pull",
        interval_s=sync_interval_s,
        age_factor=age_factor,
        admin_paused=_paused(src),
        budget_paused_until=budget_paused_until,
        now=now,
    )


def _paused(src: KnowledgeSource) -> bool:
    """Whether `src` is an assignment its administrator paused; a row whose assignment
    does not decode is not paused, and its state decides."""
    if not is_assigned(src) or src.worker_history is None:
        return False
    try:
        return assigned_config(src.worker_history.config_json).paused
    except AssignedSourceRefused:
        return False
