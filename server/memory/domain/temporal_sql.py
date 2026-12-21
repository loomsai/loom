"""The statuses a read of memory serves, and the tests of a row that holds graph facts.

One place for the status sets every leg of a read with no time field agrees on, as
values and as SQL. A read at another time judges versions by the rule in
`server.memory.domain.past_time`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

# Status values a live (non-replay) read admits. Under knowledge_time a
# 'superseded' row is admitted when its retirement postdates the anchor.
LIVE_STATUSES: tuple[str, ...] = ("active", "duplicate", "conflicted")
# Status values a read SERVES by default: a `duplicate` row is
# live — its canonical answers for it — but it is not returned unless the
# caller asks (`include_duplicates`).
SERVED_STATUSES: tuple[str, ...] = ("active", "conflicted")
# A `superseded` row is retired, not live: a later write replaced it and
# `superseded_by` names the successor. It is served only when the caller asks
# (`include_superseded`) — to explain what a value was before and why it
# changed — never by default.
SUPERSEDED_STATUS = "superseded"
# A `proposed` row is a fact written for trial. It is served
# only to a read that opts in (`include_proposed`) — the run that tests it.
# A human administrator accepts it on the graded outcomes of such runs; an
# owner-set `auto` policy rejects it at `reject_after_fails` failed ones.
PROPOSED_STATUS = "proposed"
# A row stored as the duplicate of another live row, which it names: what
# `memory.dedup_list` lists for an admin to settle and the worklist's `duplicate` kind
# counts.
DUPLICATE_SQL = "status = 'duplicate' AND duplicate_of != ''"


def served_statuses(
    *,
    include_duplicates: bool = False,
    include_superseded: bool = False,
    include_proposed: bool = False,
) -> tuple[str, ...]:
    """The status values one read admits: the served set, plus `duplicate`
    under `include_duplicates`, plus `superseded` under
    `include_superseded`, plus `proposed` under
    `include_proposed`."""
    statuses = LIVE_STATUSES if include_duplicates else SERVED_STATUSES
    if include_superseded:
        statuses = (*statuses, SUPERSEDED_STATUS)
    if include_proposed:
        statuses = (*statuses, PROPOSED_STATUS)
    return statuses


def served_status_sql(
    *,
    alias: str = "",
    include_duplicates: bool = False,
    include_superseded: bool = False,
    include_proposed: bool = False,
) -> str:
    """`status IN (...)` for a live read: the served statuses, widened by the
    caller's flags."""
    statuses = served_statuses(
        include_duplicates=include_duplicates,
        include_superseded=include_superseded,
        include_proposed=include_proposed,
    )
    return f"{_c(alias, 'status')} IN ({', '.join(repr(x) for x in statuses)})"


# A `loom.memory` row live, not deleted and not expired: the base of the holder tests.
_LIVE_UNEXPIRED_SQL = (
    f"tombstoned_at IS NULL AND status IN ({', '.join(repr(s) for s in LIVE_STATUSES)})"
    " AND (expires_at IS NULL OR expires_at > now())"
)

# An entity edge's holder: a live, unexpired row whose validity has not ended. A 'high'
# row counts: the only edges linked to it are those of the entities its writer declared
# (its value is never mined).
EDGE_HOLDER_SQL = _LIVE_UNEXPIRED_SQL + " AND (valid_to IS NULL OR valid_to > now())"

# A row whose current value may hold graph facts mined or stated from its text: an edge
# holder that is not 'high' (a 'high' row's content stays out of the shared graph). Every
# path that keeps or reopens a row's triples asks this; a point write asks its Python twin
# (`graph_holders.holds_graph_facts`) of the row it just wrote.
GRAPH_HOLDER_SQL = EDGE_HOLDER_SQL + " AND sensitivity != 'high'"

# A row whose entity types count: a graph holder whatever its validity window, since a
# type belongs to the entity, not to the dated fact that named it.
TYPE_HOLDER_SQL = _LIVE_UNEXPIRED_SQL + " AND sensitivity != 'high'"

# The statuses of a row that holds its value: live, or proposed.
VALUE_STATUSES: tuple[str, ...] = (*LIVE_STATUSES, PROPOSED_STATUS)

# A row that still holds the value it was written with, for the edges of its declared
# entities: not deleted and not retired (superseded, rejected or tombstoned), which keep
# the row's value, so the columns tell. No validity or expiry test, so a proposal or a
# fact dated in the past still counts.
EDGE_HOLDS_VALUE_SQL = (
    f"tombstoned_at IS NULL AND status IN ({', '.join(repr(s) for s in VALUE_STATUSES)})"
)

# The same, not counting a row re-set as 'high': it holds none of its value's graph facts.
HOLDS_VALUE_SQL = EDGE_HOLDS_VALUE_SQL + " AND sensitivity != 'high'"


def edge_holder_sql(entities: Sequence[str]) -> tuple[str, dict[str, Any]]:
    """(the test, its parameters) for a row still holding the value an edge between
    `entities` was projected from: not deleted or retired, and not 'high' unless the row
    names every one of them (a 'high' row keeps only the edges of the entities on it).
    With no entities, a 'high' row holds none."""
    if not entities:
        return HOLDS_VALUE_SQL, {}
    return (
        f"{EDGE_HOLDS_VALUE_SQL}"
        " AND (sensitivity != 'high' OR hasAll(entities, {edge_entities:Array(String)}))",
        {"edge_entities": sorted(set(entities))},
    )


def _c(alias: str, col: str) -> str:
    return f"{alias}.{col}" if alias else col
