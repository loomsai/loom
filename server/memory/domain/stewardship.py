"""Stewardship: who answers for a shared item, and whether its review is current.

Nothing here is stored. `state` and `problem` are derived on each read from the target's
newest assignment and review, its live head, the steward's standing and the clock, so
every surface reads one vocabulary and an interval change applies at once. A state is a
fact about attention, never about truth: no read, rank, expiry or pin path reads it.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from server.core.principals import GROUP, has_aliases
from server.memory.domain.temporal_sql import served_statuses

TargetKind = Literal["memory", "document", "namespace"]
# The first rule that matches, in this order, is the item's state.
State = Literal[
    "missing",
    "never_reviewed",
    "out_of_date",
    "correction_requested",
    "needs_evidence",
    "overdue",
    "due",
    "current",
]
Problem = Literal["unassigned", "steward_revoked", "steward_no_grant", "group_inactive"]
Result = Literal["confirmed", "correction_requested", "needs_evidence"]
# Why a target has no reviewable head: no live shared row the namespace serves, a
# high-sensitivity row, a value over REVIEWED_VALUE_MAX_BYTES, or a document stored
# without a content hash.
Unavailable = Literal["absent", "high", "size", "unhashed"]

STATES: tuple[State, ...] = get_args(State)
# The states in which an item waits for a person: every state before `due`, which is a
# review coming up.
WAITING_STATES: tuple[State, ...] = STATES[: STATES.index("due")]
PROBLEMS: tuple[Problem, ...] = get_args(Problem)

# not a setting: every surface means the same days by "due".
DUE_WINDOW_DAYS = 14
# not a setting: it stays above the due window, or an item would always be due.
MIN_INTERVAL_DAYS = 30
# not a setting: the wire model carries the bound, so every SDK validates the same days.
MAX_INTERVAL_DAYS = 730
# not a setting: one request derives every item's state, so the bound is the list's.
MAX_ITEMS = 500
# A longer text is a document. The reports' own bound is a live setting, and this one
# does not follow it.
# not a setting: lowering it would turn items under stewardship `missing`.
REVIEWED_VALUE_MAX_BYTES = 16_384
# How many of a target's reviews stewardship.get serves, newest first.
REVIEWS_SHOWN = 20


@dataclass(frozen=True)
class Assignment:
    """A target's newest `assign` row."""

    steward: str
    review_every_days: int
    actor: str
    at: datetime


@dataclass(frozen=True)
class Review:
    """One `review` row: the hash and version the reviewer read, and what they said.
    `target_revision` is the document revision that held the text; -1 on a memory's
    review and on a row stored without one."""

    result: str
    sha256: str
    target_version: int
    actor: str
    at: datetime
    target_revision: int = -1


@dataclass(frozen=True)
class Head:
    """A target's live head as stewardship reads it. `unavailable` names why it takes
    no review; a reviewable head carries the hash memory.get serves for a memory and
    knowledge.get for a document."""

    unavailable: Unavailable | None = None
    content_sha256: str = ""
    version: int = 0
    # A document's revision, which every write of its text numbers anew; 0 for a memory.
    revision: int = 0


ABSENT = Head(unavailable="absent")


def head_of(row: Mapping[str, Any] | None) -> Head | None:
    """The head a `live_revisions` row describes; ABSENT for no row or a status the
    namespace does not serve (a superseded, rejected, proposed or duplicate row). None
    for a live row that came back with neither a hash nor a reason: it was revised
    between the two reads, and the caller reads it again."""
    if row is None or row["status"] not in served_statuses():
        return ABSENT
    if row["hash_withheld"]:
        return Head(unavailable=row["hash_withheld"])
    if not row["content_sha256"]:
        return None
    return Head(content_sha256=row["content_sha256"], version=int(row["version"]))


def document_head_of(head: tuple[int, str, str, int, *tuple[Any, ...]] | None) -> Head:
    """The head of a document target from its row version, stored content hash, user
    and revision, the leading fields of the head a document read returns; ABSENT for no
    live document and for one user's document, which is not the namespace's own. A row
    stored without a hash is `unhashed`: no review can bind it."""
    if head is None:
        return ABSENT
    version, content_sha256, user_id, revision, *_ = head
    if user_id != "-":
        return ABSENT
    if not content_sha256:
        return Head(unavailable="unhashed")
    return Head(content_sha256=content_sha256, version=version, revision=revision)


def is_group(steward: str) -> bool:
    return steward.startswith(GROUP)


def names_an_account(steward: str) -> bool:
    """Whether the lower-cased `steward` is spelled as a Loom account: not an end user,
    a service account, an agent, `everyone` or `*`, none of which can call these ops."""
    return has_aliases(steward)


def steward_problem(
    steward: str, *, revoked: bool, granted: bool, live_groups: Collection[str]
) -> Problem | None:
    """What keeps the named steward from reviewing; None when nothing does. A revoked
    sign-in is reported before a missing grant: a deactivation leaves the grant."""
    if not steward:
        return "unassigned"
    if is_group(steward):
        return None if steward in live_groups else "group_inactive"
    if revoked:
        return "steward_revoked"
    return None if granted else "steward_no_grant"


def responsible(
    steward: str, problem: Problem | None, fallback: str, fallback_problem: Problem | None
) -> str:
    """The account that should act: the steward when it is a person with no problem,
    else the namespace's fallback steward when it is set and has none, else ''. A group
    names a team, and no member reviews through Loom."""
    if steward and not is_group(steward) and problem is None:
        return steward
    return fallback if fallback and fallback_problem is None else ""


def next_review_at(head: Head, review: Review | None, review_every_days: int) -> datetime | None:
    """When a confirmed review of the live content runs out; None when there is none.
    Computed from the interval in force, so a shorter interval applies at once."""
    if (
        review is None
        or head.unavailable is not None
        or review.result != "confirmed"
        or review.sha256 != head.content_sha256
    ):
        return None
    return review.at + timedelta(days=review_every_days)


def state_of(head: Head, review: Review | None, review_every_days: int, now: datetime) -> State:
    """The item's state: the first rule of `State` that holds."""
    if head.unavailable is not None:
        return "missing"
    if review is None:
        return "never_reviewed"
    if review.sha256 != head.content_sha256:
        return "out_of_date"
    if review.result == "correction_requested":
        return "correction_requested"
    if review.result == "needs_evidence":
        return "needs_evidence"
    due_at = review.at + timedelta(days=review_every_days)
    if now >= due_at:
        return "overdue"
    return "due" if due_at - now <= timedelta(days=DUE_WINDOW_DAYS) else "current"


def rewritten_since(kind: str, head: Head, review: Review | None) -> bool:
    """Whether a document's text was stored again after its newest review read it and
    still collapses to the reviewed hash: the words are the reviewed ones, the stored
    text is not the one the reviewer read. Revisions are compared, not row versions: a
    tag edit, a permission-list refresh and a restore write a new row version and carry
    the revision. Never true for a memory, whose hash is exact, or for a review that
    stored no revision."""
    return (
        kind == "document"
        and head.unavailable is None
        and review is not None
        and review.sha256 == head.content_sha256
        and 0 <= review.target_revision < head.revision
    )


def listing_order(
    state: State, problem: Problem | None, due_at: datetime | None, key: str, agent: str, kind: str
) -> tuple[int, int, datetime, str, str, str]:
    """Sort key of the list: items with a problem first, then by state as `State` orders
    them (`current` last), then the earliest next review. The item's whole address ends
    it, so no two items compare equal: a memory and a document can share a key."""
    return (problem is None, STATES.index(state), due_at or datetime.max, key, agent, kind)


def next_at(now: datetime, newest: datetime | None) -> datetime:
    """The time a new row of a target is stamped: the clock, or one millisecond past the
    target's newest row of the event when the clock is not past it, so the later write
    wins whatever the replicas' clocks say."""
    if newest is None or now > newest:
        return now
    return newest + timedelta(milliseconds=1)
