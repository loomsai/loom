"""The weekly reminder of a namespace: which week a moment falls in, whether anything
waits, and the brief of the task that says so.

A reminder is attention, never belief: it counts what waits for a person and names the
accounts that should act. Its brief holds no key, no hash and no content of the
namespace, so the task is not a second place a target's name lives in.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from server.memory.domain.stewardship import STATES

# The accounts one brief names; the rest are counted in `more_accounts`.
# not a setting: a posted brief keeps the list it was posted with, whatever the value
MAX_ACCOUNTS = 20
# For each `waiting` key that alone causes a post, the count at or above which it does.
# A key without an entry is shown in the brief and causes nothing: `proposals_pending`
# has none, since a queue in daily use always holds some. The oldest pending proposal
# causes a post once it has waited the days a review is due in, and the oldest open mark
# of a document section once it has alarmed that long. One document draft waiting for
# a person, one critical audit finding, one validation error, or finding counts that
# stopped being stored cause one, and so does one schema check that failed or went out
# of date. One source with withheld copies causes one: its copies are deleted days
# later, inside the reminder's week. The time of that deletion has no entry and alone
# causes nothing.
# not a setting: a posted brief keeps the counts it was posted with, whatever the values
TRIGGERS: dict[str, int] = {
    "proposals_oldest_days": 14,
    "stale_sections_oldest_days": 14,
    "reports_open": 1,
    "drafts_pending": 1,
    "document_drafts_pending": 1,
    "audit_critical": 1,
    "validate_errors": 1,
    "findings_not_stored": 1,
    "schema_checks_failing": 1,
    "sources_withheld": 1,
}
# The `waiting` keys the objective has words for, one and many, in the order it lists
# them. A key without an entry is written as its count and its name.
WAITING_WORDS: dict[str, tuple[str, str]] = {
    "proposals_pending": ("pending proposal", "pending proposals"),
    "reports_open": ("open report", "open reports"),
    "drafts_pending": ("draft to review", "drafts to review"),
    "document_drafts_pending": ("document draft to review", "document drafts to review"),
    # every open mark, moved code and labelled body changes too: not all are stale
    "stale_sections": ("document section to recheck", "document sections to recheck"),
    "audit_critical": ("critical audit finding", "critical audit findings"),
    "validate_errors": ("validation error", "validation errors"),
    "schema_checks_failing": (
        "schema check failed or went out of date",
        "schema checks failed or went out of date",
    ),
}
# The keys that are flags, each with the clause it adds when set, after the counted ones.
WAITING_FLAGS: dict[str, str] = {"findings_not_stored": "daily findings are no longer stored"}
# The keys a clause states in brackets, the days its oldest has waited, by the key of
# the clause; neither has a clause of its own.
OLDEST_PROPOSAL = "proposals_oldest_days"
OLDEST_STALE = "stale_sections_oldest_days"
OLDEST_DOCUMENT_DRAFT = "document_drafts_oldest_days"
OLDEST: dict[str, str] = {
    "proposals_pending": OLDEST_PROPOSAL,
    "stale_sections": OLDEST_STALE,
    "document_drafts_pending": OLDEST_DOCUMENT_DRAFT,
}
# The sources clause: the number of assigned sources whose copies are withheld, and the
# earliest time one of them is deleted, in epoch seconds, which the clause states in
# brackets as a UTC date and which has no clause of its own.
SOURCES_WITHHELD = "sources_withheld"
SOURCES_DELETE_AT = "sources_delete_at"
# The states that wait for a person, in the order the brief counts them.
WAITING_STATES: tuple[str, ...] = tuple(s for s in STATES if s != "current")
# Each state as the objective words it: the dashboard's label, in lower case
# (tests/unit/test_namespace_reminder_worker.py reads the labels).
STATE_WORDS: dict[str, str] = {
    "missing": "item unavailable",
    "never_reviewed": "no review recorded",
    "out_of_date": "changed since review",
    "correction_requested": "correction requested",
    "needs_evidence": "needs evidence",
    "overdue": "overdue",
    "due": "due soon",
}


def week_key(now: datetime) -> str:
    """The ISO week `now` falls in, in UTC: `<ISO year>-W<two-digit week>`. A week
    starts on Monday, and a naive `now` is read as UTC."""
    at = now.astimezone(UTC) if now.tzinfo is not None else now
    year, week, _ = at.isocalendar()
    return f"{year}-W{week:02d}"


def idempotency_key(namespace: str, week: str) -> str:
    """The create key of the namespace's reminder of `week`: one task a week."""
    return f"reminder:{namespace}:{week}"


def anything_waits(
    by_state: Mapping[str, int], nobody_to_act: int, waiting: Mapping[str, int]
) -> bool:
    """Whether a reminder is due: an item in a state other than `current`, an item
    nobody can act on, or a `waiting` count at or above its entry in `TRIGGERS`."""
    if nobody_to_act > 0 or any(by_state.get(state, 0) > 0 for state in WAITING_STATES):
        return True
    return any(key in TRIGGERS and count >= TRIGGERS[key] for key, count in waiting.items())


def objective(
    namespace: str, by_state: Mapping[str, int], nobody_to_act: int, waiting: Mapping[str, int]
) -> str:
    """One sentence: a clause for each count above zero, the states first, then the
    items nobody can act on, then the `waiting` keys: those of `WAITING_WORDS` in its
    order, the flags of `WAITING_FLAGS`, the sources with withheld copies, then every
    other key by name, as its count and its name."""
    clauses = [
        f"{by_state[state]} {STATE_WORDS[state]}"
        for state in WAITING_STATES
        if by_state.get(state, 0) > 0
    ]
    if nobody_to_act > 0:
        clauses.append(f"{nobody_to_act} with nobody to act")
    for key, (one, many) in WAITING_WORDS.items():
        n = waiting.get(key, 0)
        if n > 0:
            clauses.append(f"{n} {one if n == 1 else many}" + _oldest(key, waiting))
    clauses += [words for key, words in WAITING_FLAGS.items() if waiting.get(key, 0) > 0]
    clauses += _sources(waiting)
    worded = {*WAITING_WORDS, *WAITING_FLAGS, *OLDEST.values(), SOURCES_WITHHELD, SOURCES_DELETE_AT}
    clauses += [
        f"{n} {key.replace('_', ' ')}"
        for key, n in sorted(waiting.items())
        if n > 0 and key not in worded
    ]
    return f"Waiting in {namespace}: {', '.join(clauses)}."


def _oldest(key: str, waiting: Mapping[str, int]) -> str:
    """What a clause of `OLDEST` adds: the days its oldest has waited, when any."""
    days = waiting.get(OLDEST[key], 0) if key in OLDEST else 0
    if days <= 0:
        return ""
    return f" (oldest {days} {'day' if days == 1 else 'days'})"


def _sources(waiting: Mapping[str, int]) -> list[str]:
    """The clause of the sources with withheld copies, when any, with the UTC date the
    first deletion is due on when the map holds its time."""
    n = waiting.get(SOURCES_WITHHELD, 0)
    if n <= 0:
        return []
    clause = f"{n} {'source' if n == 1 else 'sources'} with withheld copies"
    at = waiting.get(SOURCES_DELETE_AT, 0)
    if at <= 0:
        return [clause]
    return [f"{clause} (first deletion due {datetime.fromtimestamp(at, UTC).date().isoformat()})"]


def brief(
    namespace: str,
    week: str,
    *,
    by_state: Mapping[str, int],
    nobody_to_act: int,
    should_act: Mapping[str, int],
    waiting: Mapping[str, int],
    public_base_url: str,
) -> dict[str, Any]:
    """The task's brief: the counts of the moment it is posted, the accounts that
    should act (the `MAX_ACCOUNTS` with the most items, then by name) and the address of
    the tab that lists the items. `accounts` repeats those accounts in lower case, the
    form user erasure matches a reminder by."""
    ranked = sorted(should_act.items(), key=lambda entry: (-entry[1], entry[0]))
    named = ranked[:MAX_ACCOUNTS]
    path = f"/admin/review_queue?namespace={quote(namespace, safe='')}&tab=stewardship"
    return {
        "objective": objective(namespace, by_state, nobody_to_act, waiting),
        "namespace": namespace,
        "week": week,
        "stewardship": {
            **{state: int(by_state.get(state, 0)) for state in WAITING_STATES},
            "nobody_to_act": nobody_to_act,
        },
        "responsible": [{"account": account, "items": items} for account, items in named],
        "accounts": [account.lower() for account, _ in named],
        "more_accounts": len(ranked) - len(named),
        "waiting": {key: int(n) for key, n in sorted(waiting.items())},
        "url": public_base_url.rstrip("/") + path,
    }
