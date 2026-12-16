"""The scenarios with no fixture, and why.

- U06, sources disagree about one period. Two claims about one span are two revisions of one key, and the one recorded last answers. Keeping both as standing claims needs a lineage for each source, which the version history does not keep. Both versions are in `memory.history`.
- U07, evidence copied or repeated. Counting independent sources needs the same lineage for each source.
- U13, a source is retracted. Finding every claim a source supports needs a link from sources to claims that the history does not keep. One memory is withdrawn by `memory.reject` (U14) or `memory.delete` (U22).
- U15, a key renamed or merged. A move writes a new key; nothing joins the old key's history to it, so the new key has no recorded assertion before the move.
- U16, several roles or contexts. Not a question about time: contexts are separate keys or identity tuples, each with its own history.
- U17, session, project and user overrides. Precedence between scopes is the identity tuple of the read, resolved as on a read with no time field; a read at another time addresses one identity tuple in one namespace.
- U19, a summary over mixed periods. A summary row has no date for each member and can quote members removed since, so it is left out of a search at another time; by key it is read as any row, with its own dates.

A path a scenario with a fixture does not run on has its reason in `path_reason`.
"""

from __future__ import annotations

SCENARIOS = {
    "U06": "Two claims about one span are two revisions of one key, and the one recorded last answers. Keeping both as standing claims needs a lineage for each source, which the version history does not keep. Both versions are in `memory.history`.",
    "U07": "Counting independent sources needs the same lineage for each source.",
    "U13": "Finding every claim a source supports needs a link from sources to claims that the history does not keep. One memory is withdrawn by `memory.reject` (U14) or `memory.delete` (U22).",
    "U15": "A move writes a new key; nothing joins the old key's history to it, so the new key has no recorded assertion before the move.",
    "U16": "Not a question about time: contexts are separate keys or identity tuples, each with its own history.",
    "U17": "Precedence between scopes is the identity tuple of the read, resolved as on a read with no time field; a read at another time addresses one identity tuple in one namespace.",
    "U19": "A summary row has no date for each member and can quote members removed since, so it is left out of a search at another time; by key it is read as any row, with its own dates.",
}

# The paths a scenario with a fixture runs on.
RUN = {
    "U01": ("exact", "search", "ask", "record", "graph"),
    "U02": ("exact", "search", "ask"),
    "U03": ("exact", "search", "ask"),
    "U04": ("exact", "search", "ask", "record"),
    "U05": ("exact", "search", "ask"),
    "U08": ("exact", "search"),
    "U09": ("exact", "search"),
    "U10": ("exact",),
    "U11": ("exact", "search"),
    "U12": ("exact", "search", "ask"),
    "U14": ("exact", "search"),
    "U18": ("exact", "record", "search"),
    "U20": ("exact", "search"),
    "U21": ("exact", "search"),
    "U22": ("exact", "search", "ask"),
    "U23": ("exact",),
    "U24": ("exact", "search", "ask"),
    "U25": ("exact", "search", "ask", "graph"),
}

_GRAPH = (
    "The graph is today's projection: `facts.list` with a date filters today's state and "
    "says so (U01, U25). A scenario that needs the graph as it was is not covered."
)
_RECORD = (
    "The scenario asks about the versions of a memory key. A typed record is read at "
    "another time by the same rule, which U01, U04 and U18 run."
)
_RECORD_U02 = (
    "A typed record about an older span replaces the active one: typed records have no "
    "bounded correction, so late evidence cannot be written as one."
)
_ASK = (
    "`memory.ask` answers from the hits of the same search, which this scenario's search "
    "path checks; U01 to U05, U12, U22, U24 and U25 run the answer itself."
)
_SEARCH = (
    "The scenario is about the version history and the preconditions of a write, which "
    "a search does not read."
)
_BY_PATH = {"graph": _GRAPH, "record": _RECORD, "ask": _ASK, "search": _SEARCH}


def path_reason(scenario_id: str, path: str) -> str:
    """Why `scenario_id` does not run on `path`, or an empty string when it does."""
    if path in RUN[scenario_id]:
        return ""
    if (scenario_id, path) == ("U02", "record"):
        return _RECORD_U02
    return _BY_PATH[path]
