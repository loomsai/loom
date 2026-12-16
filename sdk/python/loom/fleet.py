"""The namespaces a person's view of runs and questions reads: every namespace the person
can read that can hold them, at most `FLEET_MAX`, the configured one first, then by name.

The rule is docs/features/runs.md's ("Which namespaces a person's view reads").
`tests/fixtures/fleet_namespaces.json` holds the cases every copy of it is tested
against, this one included.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loom.errors import LoomError

if TYPE_CHECKING:
    from loom.agent import Agent

# The most namespaces one read names (`question_namespaces`, `run.active`).
FLEET_MAX = 20
# Kinds that hold no runs or questions: reference data, collections and personal
# namespaces. A row with no kind reads as a memory namespace.
RUNLESS_KINDS = frozenset({"code", "tracker", "qa", "collection", "personal"})
# A namespace name a person can select; never the wildcard or an empty name.
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")
_COLLECTION_PREFIX = "col-"


@dataclass(frozen=True, slots=True)
class Fleet:
    """The namespaces to read, in order, and how many the rule kept before the limit."""

    namespaces: tuple[str, ...]
    total: int

    def note(self) -> str:
        """What a cut fleet says, such as "Showing 20 of 34 namespaces"; "" when the limit
        left none out."""
        shown = len(self.namespaces)
        return f"Showing {shown} of {self.total} namespaces" if self.total > shown else ""


def _kept(row: Mapping[str, Any]) -> bool:
    name = str(row.get("namespace") or "")
    return (
        _NAME.fullmatch(name) is not None
        and not name.startswith(_COLLECTION_PREFIX)
        and row.get("status", "active") == "active"
        and row.get("kind", "memory") not in RUNLESS_KINDS
    )


def fleet_namespaces(
    rows: Sequence[Mapping[str, Any]], configured: str, *, limit: int = FLEET_MAX
) -> Fleet:
    """The fleet of `namespace.list_mine` rows: each active row of a valid name, not a
    collection, whose kind can hold runs, each name once; `configured` first when it is
    kept, the rest by code point (never a locale's order), cut to `limit`."""
    names = list(dict.fromkeys(str(row["namespace"]) for row in rows if _kept(row)))
    rest = sorted(name for name in names if name != configured)
    ordered = [configured, *rest] if configured in names else rest
    return Fleet(tuple(ordered[:limit]), len(names))


async def read_fleet(
    agent: Agent,
    configured: str,
    *,
    only: Sequence[str] = (),
    transient: Callable[[LoomError], bool] | None = None,
) -> Fleet:
    """The fleet of the caller's memberships, or the namespaces of `only` (`--namespace`)
    as given. When the membership read fails, `configured` alone when the rule keeps its
    name, as a row of no kind (never `*` or a collection); else none. A failure
    `transient` names is raised instead, for a caller that reads again."""
    if only:
        names = tuple(dict.fromkeys(only))
        return Fleet(names, len(names))
    try:
        answer = await agent.call("namespace.list_mine", {})
    except LoomError as e:
        if transient is not None and transient(e):
            raise
        return Fleet((configured,), 1) if _kept({"namespace": configured}) else Fleet((), 0)
    rows = [row for row in answer.get("rows") or [] if isinstance(row, Mapping)]
    return fleet_namespaces(rows, configured)
