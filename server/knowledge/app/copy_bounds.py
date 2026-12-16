"""Whether a source assigned to a worker subject has turns further apart than a copy
bound, and what a change of a bound answers about such sources.

A source's copies are withheld once nobody verified its connection within
`copy_freshness.bound_seconds()` and deleted past
`knowledge_source_worker_copy_max_age_seconds`, both counted from its worker's last turn
that ended without an error. A source whose verified turns are further apart than a
bound loses its copies between every two turns. `outside_bound` says so on the source
list; `advise` says so in the answer of the settings change that made it true, with the
sources named. Neither refuses a value, and neither changes what is served.
"""

from __future__ import annotations

from typing import Any, Literal

from server.core.ch import set_query_tag
from server.core.repo_base import _CHClient
from server.knowledge.app import copy_freshness
from server.knowledge.store import sources as store
from server.settings import (
    COPY_MAX_AGE_SETTING,
    COPY_WITHHOLD_SETTING,
    FULL_SYNC_INTERVAL_SETTING,
    settings,
)

# The settings a change of which is checked.
_CHECKED = (COPY_MAX_AGE_SETTING, COPY_WITHHOLD_SETTING, FULL_SYNC_INTERVAL_SETTING)
# Sources one warning names; the rest are counted.
NAMED_SOURCES = 20  # not a setting: bounds one settings change's answer


def outside_bound(gap: int) -> Literal["", "withhold", "delete"]:
    """Which bound a source whose verified turns are `gap` seconds apart is outside of:
    `delete` when the gap is above the copy age bound, else `withhold` when it is above
    the bound past which copies stop being served, else ''. A gap equal to a bound is
    inside it. Both settings are read on every call."""
    if gap > int(settings.knowledge_source_worker_copy_max_age_seconds):
        return "delete"
    return "withhold" if gap > copy_freshness.bound_seconds() else ""


async def advise(
    name: str,
    *,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The warnings a stored change of setting `name` answers, from its row before and
    after. A copy bound: one `bound_shorter_than_turns` when an active assigned source
    of any org has a stored gap above the value now in force, with NAMED_SOURCES of
    them and how many `more` there are; a source with fewer than two verified turns has
    no stored gap and is judged by the list's flag alone. The full sync interval: one
    `interval_reaches_bound` when the value is at or above `bound_seconds()`, with no
    read. Any other setting, and a setting this build lacks, reads nothing and answers
    []."""
    if before is None or after is None or name not in _CHECKED:
        return []
    was = {"setting": name, "previous": before["value"], "previous_source": before["source"]}
    value = int(after["value"])
    if name == FULL_SYNC_INTERVAL_SETTING:
        reaches = value >= copy_freshness.bound_seconds()
        return [{"code": "interval_reaches_bound", **was}] if reaches else []
    set_query_tag("settings.copy_bounds")
    found, sources = await store.sources_with_gap_above(value, limit=NAMED_SOURCES, ch=ch)
    if not found:
        return []
    named = [s._asdict() for s in sources]
    return [
        {"code": "bound_shorter_than_turns", **was, "sources": named, "more": found - len(named)}
    ]


__all__ = [
    "NAMED_SOURCES",
    "advise",
    "outside_bound",
]
