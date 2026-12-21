"""How a change of a decision a document rests on reads on its link and its decision mark.

A `rests_on` edge records the decision as the document was written or confirmed against
it (`Seen`); the decision-link pass reads it as it is now (`Now`) and plans, per
document, the decision mark's parts and the edge versions that follow (`plan_document`).
The seen version and digest are never changed here: only a write or a confirm moves
them, so a decision revised and revised back closes its part `decision_returned`.

Pure: no I/O. Apart from `decision_links` because the link rules import that module.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from server.knowledge.domain import marks
from server.knowledge.domain.decision_links import ChangeKind, join_address, split_address
from server.knowledge.domain.document_links import (
    EdgeFacts,
    EdgeState,
    EdgeWrite,
    LinkDiff,
    edge_user,
)
from server.knowledge.domain.marks import Close, CloseHow, Mark, Part, PartChange
from server.knowledge.domain.sections import DOCUMENT_KEY
from server.memory.domain.decision_digest import NO_OUTCOME
from server.memory.domain.decision_schema import is_decision_key

CAUSE: marks.Cause = "decision"
_CLAIMS_HEX = 32  # target_sha256 is the claims digest, then the outcome digest


@dataclass(frozen=True)
class Seen:
    """What a rests_on edge says the document was written or confirmed against."""

    address: str
    revision: int  # target_revision
    claims: str  # target_sha256[:32]
    outcome: str  # target_sha256[32:]
    state: EdgeState  # live | revised | deleted

    @classmethod
    def of(cls, edge: EdgeFacts) -> Seen:
        return cls(
            join_address(edge.target_namespace, edge.target_uri),
            edge.target_revision,
            edge.target_sha256[:_CLAIMS_HEX],
            edge.target_sha256[_CLAIMS_HEX:],
            edge.state,
        )


@dataclass(frozen=True)
class Now:
    """The decision as the system reads it now (a `KeyState`, projected: domain code
    imports no app code)."""

    exists: bool
    live: bool
    ordinal: int
    claims: str
    outcome: str
    success: bool | None
    departure: Literal["superseded", "retired", "expired"] | None
    successor: str  # <ns>/decision:<hex>, or ''
    changed_at: datetime | None
    team_live: bool
    last_user_id: str  # with team_live, what edge_user reads


@dataclass(frozen=True)
class DecisionChange:
    kind: ChangeKind
    successor: str = ""
    worked: bool | None = None


def classify(seen: Seen, now: Now) -> DecisionChange | None:
    """What changed since the document saw the decision; None for nothing that marks. A
    key the document keeps after its decision left (`seen.state == "deleted"`, a confirm)
    is never marked for leaving again."""
    if not now.live:
        if seen.state == "deleted":
            return None
        return DecisionChange(now.departure or "retired", successor=now.successor)
    if now.claims != seen.claims:
        return DecisionChange("revised")
    if now.outcome != seen.outcome and now.outcome != NO_OUTCOME:
        return DecisionChange("outcome_recorded", worked=now.success)
    return None


Move = tuple[Mark | None, Mark]  # (before, after) of a decision mark


@dataclass(frozen=True)
class DocumentPlan:
    mark: Move | None  # (before, after) of the decision mark
    edges: LinkDiff  # edge versions
    opened: int  # 1 when a mark opens where none was open
    updated: int  # 1 when an open mark's parts were added or changed
    closed: int  # parts closed
    gone: frozenset[str] = frozenset()  # addresses whose decision holds no row
    # the mark as `mark` leaves it, then with the addresses of `gone` scrubbed: a version
    # of its own, so the version that closes a part still names it and writes its event
    scrub: Move | None = None

    @property
    def empty(self) -> bool:
        """Nothing to write: the pass does not claim the document."""
        return self.mark is None and self.scrub is None and not self.edges.writes

    def moves(self) -> list[Move]:
        """The mark versions to write, in order."""
        return [m for m in (self.mark, self.scrub) if m is not None]


def scrub_move(mark: Mark | None, gone: Collection[str]) -> Move | None:
    """(mark, mark with the addresses of `gone` scrubbed), or None when it names none."""
    if mark is None or not gone:
        return None
    scrubbed = marks.scrub_addresses(mark, gone)
    return None if scrubbed is mark else (mark, scrubbed)


def _edge_write(edge: EdgeFacts, now: Now, checked_at: datetime, state: EdgeState) -> EdgeWrite:
    return EdgeWrite(
        edge,
        {
            "state": state,
            "target_revision_now": now.ordinal,
            "target_user_id": edge_user(now),
            "checked_at": checked_at,
        },
    )


def _part_change(
    edge: EdgeFacts, seen: Seen, now: Now, change: DecisionChange, changed_at: str
) -> PartChange:
    return PartChange(
        key=seen.address,
        kind="decision",
        channel="frontmatter",
        declared="",
        state=marks.DECISION_STATE[change.kind],
        change_kind=change.kind,
        commit="",
        author="",
        place=None,
        was=None,
        revision_used=seen.revision,
        revision_now=now.ordinal,
        successor=change.successor,
        worked=change.worked,
        changed_at=changed_at,
        row_version=edge.row_version,
    )


def plan_document(
    doc: tuple[str, str],
    edges: Sequence[tuple[EdgeFacts, Now]],
    mark: Mark | None,
    *,
    org: str,
    at: datetime,
    checked_at: datetime,
) -> DocumentPlan:
    """One document's decision mark and edges after the changes of `edges`' decisions,
    each edge with its decision as read now; `mark` the document's open decision mark.
    Per edge, oldest row version first: a decision that holds no row closes its part
    `decision_gone`, ends the edge and is scrubbed from the mark (`scrub`); a change raises or
    advances its part and moves the edge to `revised` or `deleted`; a decision back at
    what the document saw closes its part `decision_returned`; a key back after a confirm
    goes live; an edge whose user no longer follows the decision's rows takes the new
    one. An edge is written only when its state or its user changes."""
    current = mark if mark is not None and mark.open else None
    open_at = {p["key"]: p for p in marks.open_parts(current)} if current else {}
    raised: list[PartChange] = []
    gone_keys: list[str] = []
    returned: list[str] = []
    writes: list[EdgeWrite] = []
    gone: set[str] = set()
    for edge, now in sorted(edges, key=lambda e: (e[0].row_version, e[0].edge_id)):
        seen = Seen.of(edge)
        part = open_at.get(seen.address)
        if not now.exists:
            gone.add(seen.address)
            if part is not None:
                gone_keys.append(seen.address)
            writes.append(EdgeWrite(edge, {}, end=True))
            continue
        user = edge_user(now)
        change = classify(seen, now)
        if change is not None:
            if now.changed_at is not None:
                changed_at = marks.iso(now.changed_at)
            else:
                changed_at = "" if part is not None else marks.iso(at)
            raised.append(_part_change(edge, seen, now, change, changed_at))
            state: EdgeState = (
                "deleted" if marks.DECISION_STATE[change.kind] == "deleted" else "revised"
            )
            if edge.state != state or edge.target_user_id != user:
                writes.append(_edge_write(edge, now, checked_at, state))
        elif (
            part is not None
            and now.live
            and (now.claims, now.outcome) == (seen.claims, seen.outcome)
        ):
            returned.append(seen.address)
            writes.append(_edge_write(edge, now, checked_at, "live"))
        elif seen.state == "deleted" and now.live:
            writes.append(_edge_write(edge, now, checked_at, "live"))
        elif edge.target_user_id != user:
            writes.append(EdgeWrite(edge, {"target_user_id": user, "checked_at": checked_at}))
    after = current
    opened = updated = 0
    if raised:
        mark_id = marks.episode_id(org, *doc, DOCUMENT_KEY, CAUSE, marks.opened_by(raised[0]))
        moved = marks.raise_parts(
            current,
            raised,
            namespace=doc[0],
            source_uri=doc[1],
            cause=CAUSE,
            section_key=DOCUMENT_KEY,
            section_path=(),
            section_sha256="",
            at=at,
            mark_id=mark_id,
        )
        if moved is not None:
            opened, updated = (1, 0) if current is None else (0, 1)
            after = moved
    closed = 0
    closes: tuple[tuple[CloseHow, list[str]], ...] = (
        ("decision_gone", gone_keys),
        ("decision_returned", returned),
    )
    for how, keys in closes:
        if after is not None and keys:
            close = Close(how, marks.WORKER_ACTOR, "worker", "worker", at)
            if (shut := marks.close_parts(after, keys, close)) is not None:
                closed += len(marks.closed_parts(after, shut))
                after = shut
    move = (current, after) if after is not None and after is not current else None
    return DocumentPlan(
        move,
        LinkDiff(tuple(writes)),
        opened,
        updated,
        closed,
        frozenset(gone),
        scrub_move(after, gone),
    )


def addresses_in(parts: Sequence[Part], namespaces: Collection[str] | None = None) -> set[str]:
    """The decision addresses the `decision` parts of `parts` hold (a part's `key` and
    `successor`, each `<namespace>/decision:<16 hex>`) whose namespace is in
    `namespaces` (any with None). A key that is no address (`erased:<i>`) and every part
    of another kind are never one."""
    out: set[str] = set()
    for p in parts:
        if p["kind"] != "decision":
            continue
        for address in (p["key"], p["successor"]):
            ns, key = split_address(address)
            if (namespaces is None or ns in namespaces) and is_decision_key(key):
                out.add(address)
    return out


def namespace_needles(namespaces: Sequence[str]) -> list[str]:
    """The opening of a JSON string holding an address in one of `namespaces`, as
    `marks.encode_parts` writes it (ASCII JSON, so the bytes are known): what a read of
    the stored parts matches an address of those namespaces by."""
    return [json.dumps(join_address(ns, "decision:"))[:-1] for ns in namespaces]
