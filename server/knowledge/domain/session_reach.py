"""Which raw turns a caller may read in each namespace (docs/architecture/security.md,
"Session reach").

In a namespace that is the caller's own, or whose Record conversations switch is on, every
session. Elsewhere only the turns whose `writer` is in the caller's writer list: the
caller's `session_owner()` and, for a person, the general tokens they made that read
through their grants. A turn with no writer ('', written before writers were recorded) is
nobody's. The same writer list decides who may delete a session (`delete_verdict`). Pure:
`server.knowledge.app.session_reach` reads the directory rows and the writer list.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

_DAY_S = 86_400  # not a setting: the seconds in a day

# Whether a caller may delete a session: "allowed", "part" (they wrote some of it, not all)
# or "none" (they wrote none of it, or it has no rows).
DeleteVerdict = Literal["allowed", "part", "none"]


@dataclass(frozen=True, slots=True)
class NamespaceReach:
    namespace: str
    # Every session is readable here: the namespace is own, or it records conversations.
    everyone: bool
    own: bool
    recording: bool
    # Epoch seconds a turn must be at or after to be served; 0 = no retention window.
    not_before_s: int
    # The directory row's owner, '' for a namespace with no row.
    owner_email: str


@dataclass(frozen=True, slots=True)
class Reach:
    # The caller's `session_owner()`; may be ''.
    me: str
    # The caller's writer list (`my_writer_list`); () when `me` is ''.
    mine: tuple[str, ...]
    by_ns: Mapping[str, NamespaceReach]

    def split(self, *, mine: bool = False) -> tuple[list[str], list[str]]:
        """(everyone, mine_only): the namespaces where every session is read, and those
        where only the writer list's are. `mine` (a search for the caller's own sessions)
        puts every namespace in mine_only. A caller with an empty writer list gets no
        mine_only namespace: no row is theirs."""
        everyone = [ns for ns, r in self.by_ns.items() if r.everyone and not mine]
        mine_only = [ns for ns, r in self.by_ns.items() if mine or not r.everyone]
        return everyone, mine_only if self.mine else []

    def floor_months(self) -> dict[str, int]:
        """namespace -> the month (YYYYMM, UTC) its retention window starts in, for each
        namespace that has a window: the first month of word statistics read for it."""
        return {
            ns: int(datetime.fromtimestamp(r.not_before_s, UTC).strftime("%Y%m"))
            for ns, r in self.by_ns.items()
            if r.not_before_s > 0
        }


def reach_from_rows(
    rows: Iterable[Mapping[str, Any]],
    namespaces: Iterable[str],
    *,
    me: str,
    mine: tuple[str, ...],
    owned: set[str],
    now_s: int,
    deployment_days: int,
) -> Reach:
    """The reach in each of `namespaces` from their directory rows (`session_reach_rows`).
    A namespace with no row records nothing. Its retention window is its own days, else
    its org's, else `deployment_days`, the order `namespace.get` reports."""
    by_row = {str(r["namespace"]): r for r in rows}
    by_ns: dict[str, NamespaceReach] = {}
    for ns in namespaces:
        row = by_row.get(ns, {})
        own = ns in owned
        recording = bool(row.get("conversation_logging_enabled"))
        days = (
            int(row.get("retention_days") or 0)
            or int(row.get("org_retention_days") or 0)
            or deployment_days
        )
        by_ns[ns] = NamespaceReach(
            namespace=ns,
            everyone=own or recording,
            own=own,
            recording=recording,
            not_before_s=max(0, now_s - days * _DAY_S) if days > 0 else 0,
            owner_email=str(row.get("owner_email") or ""),
        )
    return Reach(me=me, mine=mine, by_ns=by_ns)


# Rows of a namespace where every session is read, and rows of the others whose writer is in
# the caller's list; `writer != ''` keeps a row with no writer nobody's whatever the list holds.
_REACH_SQL = (
    "(namespace IN {reach_everyone:Array(String)}"
    " OR (namespace IN {reach_mine_ns:Array(String)}"
    " AND writer IN {reach_writers:Array(String)} AND writer != ''))"
)
# A turn older than its namespace's retention window, which the sweep has yet to remove.
_RETENTION_SQL = (
    " AND toUnixTimestamp({column}) >= transform(toString(namespace),"
    " {reach_floor_ns:Array(String)}, {reach_floor_s:Array(UInt32)}, toUInt32(0))"
)


def reach_sql(
    reach: Reach, params: dict[str, Any], *, time_column: str = "", mine: bool = False
) -> str:
    """The reach predicate of a statement over `reach`'s namespaces, its values bound into
    `params`. With `time_column`, a turn before its namespace's retention window is left
    out too (the term is dropped when no namespace has a window). `mine` keeps only the
    caller's own turns in every namespace. The arrays are bound, so the statement text is
    the same for any number of namespaces."""
    everyone, mine_only = reach.split(mine=mine)
    params["reach_everyone"] = everyone
    params["reach_mine_ns"] = mine_only
    params["reach_writers"] = list(reach.mine)
    floors = {ns: r.not_before_s for ns, r in reach.by_ns.items() if r.not_before_s > 0}
    if not time_column or not floors:
        return _REACH_SQL
    params["reach_floor_ns"] = list(floors)
    params["reach_floor_s"] = list(floors.values())
    return _REACH_SQL + _RETENTION_SQL.replace("{column}", time_column)


def delete_verdict(
    writers: Collection[str], mine: Collection[str], *, admin: bool
) -> DeleteVerdict:
    """Whether a caller may delete a session whose rows were written by `writers`: an admin
    of its namespace may, and so may a caller every one of whose writers is in their writer
    list `mine`. A row with no writer ('', written before writers were recorded) is in no
    list, so only an admin deletes a session that holds one. "part" when the caller wrote
    some of the session but not all of it, "none" when they wrote none of it or it has no
    rows."""
    held, ours = set(writers), set(mine) - {""}
    if not held:
        return "none"
    if admin or held <= ours:
        return "allowed"
    return "part" if held & ours else "none"
