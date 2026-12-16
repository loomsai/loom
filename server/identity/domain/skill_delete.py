"""What a `skill.delete` writes and removes, read from the rows of the name.

A delete is an act. Its `delete` row voids a revision, or with an empty hash every
revision up to its number (`skill_state.fold`), from the moment it lands; the rows the
act names leave the table after it. `planned` is the row a call writes, `recorded_seq`
the row an earlier call wrote, and `removals` the removals a call runs: those that
still find a row (`left`). Pure, no I/O.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from server.identity.domain.skill_state import (
    ARCHIVED,
    DELETE,
    PUBLISH,
    REJECT,
    SAVE,
    Row,
    Served,
    SkillState,
)

# The acts that leave the table with their revision. Its `delete` row is the record of
# it, and an `archive` row keeps the skill unserved.
REVISION_ACTS = (SAVE, PUBLISH, REJECT)


@dataclass(frozen=True)
class Planned:
    """The `delete` row a call writes. An empty `content_sha256` voids every revision
    up to `revision`. `voided` counts the revisions the row voids. `unserved` is the
    served revision when the call stops the skill being served, None when it leaves
    what is served alone. `archive` is the revision and the hash the `archive` row
    above the `delete` row names, None when the call writes none."""

    seq: int
    revision: int
    content_sha256: str
    voided: int
    unserved: Served | None
    archive: tuple[int, str] | None


def _named(served: Served | None) -> tuple[int, str] | None:
    return (served.revision, served.content_sha256) if served else None


def planned(state: SkillState, revision: int) -> Planned | None:
    """The `delete` row of a call that names `revision`, 0 for the whole skill. None
    when the call voids nothing: no such skill, a revision that was never saved, and
    one a `delete` row already voids."""
    if not revision:
        if not state.latest_revision:
            return None
        # The highest number any row holds, void ones included: once the rows below
        # this one are gone, it alone keeps the next save above every number given.
        highest = state.next_revision - 1
        # The removal takes the rows that archived the skill. A row above the `delete`
        # row keeps a later save of the name `archived`, before the removal and after.
        kept = (highest, "") if state.state == ARCHIVED else None
        archive = _named(state.served) or kept
        return Planned(state.next_seq, highest, "", len(state.revisions), state.served, archive)
    target = state.revisions.get(revision)
    # A row without a hash would void every revision up to the number, not this one.
    if target is None or not target.content_sha256:
        return None
    served = state.served if state.served and state.served.revision == revision else None
    return Planned(state.next_seq, revision, target.content_sha256, 1, served, _named(served))


def recorded_seq(rows: Sequence[Row], revision: int) -> int:
    """The `seq` of the last `delete` row that voids what a call names: the row of
    `revision`, else a row of the whole skill at or above its number; with 0, a row of
    the whole skill. 0 when no row does."""
    deletes = [r for r in rows if r["act"] == DELETE]
    named = [r for r in deletes if r["content_sha256"] and int(r["revision"]) == revision]
    whole = [r for r in deletes if not r["content_sha256"] and int(r["revision"]) >= revision]
    return max((int(r["seq"]) for r in named or whole), default=0)


def left(rows: Sequence[Row], revision: int, below_seq: int) -> int:
    """How many of `rows` the removal below `below_seq` still finds: every row of the
    name for the whole skill (`revision` 0), else the `REVISION_ACTS` rows of
    `revision`. A row at or above `below_seq` is never one: the `delete` row and what
    was written after it stay."""
    return sum(
        1
        for r in rows
        if int(r["seq"]) < below_seq
        and (not revision or (int(r["revision"]) == revision and r["act"] in REVISION_ACTS))
    )


def removals(rows: Sequence[Row], revision: int, below_seq: int) -> list[tuple[int, int]]:
    """The removals a call runs, each as the revision it names (0: every row of the
    name) and the `seq` it removes below, and only those that still find a row
    (`left`). The first is the call's own, below `below_seq`. A call that names the
    whole skill also runs the removal of each revision a `delete` row above
    `below_seq` names: no row of the whole skill covers those rows, and they hold text
    of the skill."""
    named = [(revision, below_seq)]
    if not revision:
        named += [
            (int(r["revision"]), int(r["seq"]))
            for r in rows
            if r["act"] == DELETE and r["content_sha256"] and int(r["seq"]) > below_seq
        ]
    return [(number, seq) for number, seq in named if left(rows, number, seq)]
