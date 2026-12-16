"""What `skill.usage` reports of a namespace's skills: which fetches count, what is
stale, and the sentences that say what the numbers mean.

A fetch is one answered `skill.get` whose hash is that of a revision that is or was
published, made after that revision's first `publish` row. `published` names those
revisions and `hash_times` the time each counts from; the store's statement keeps the
ledger rows of their hashes from that time on and answers them in groups, and `counts`
makes one entry a revision of them. A read by an inspector (the dashboard, the
assistant, a command that shows a skill) is a look: it is shown beside the fetches and
never counted as one.

Every sentence of a report is built here, from the counts, so a command and a page
print the server's words. A count is a lower bound, because the ledger can drop a
row, and no sentence says what a session did with the text it fetched. Pure, no I/O.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from server.identity.domain.skill_state import (
    PUBLISH,
    PUBLISHED,
    SUPERSEDED,
    WITHDRAWN,
    Row,
    SkillState,
)

# not a setting: a stale code means the same age on every deployment that answers it
DRAFT_WAITING_DAYS = 14
# not a setting: the most groups one report folds; a read cut here says so in its statement
FETCH_GROUPS_MAX = 10_000
# The most original namespaces one report reads to compare its forks with.
# not a setting: the report's statement names the number and counts the forks past it
FORK_NAMESPACES_MAX = 20
# The most evidence entries one report checks.
# not a setting: a report cut here says so in its statement
EVIDENCE_CHECKS_MAX = 1_000

# The stale codes, a closed set: each is proven by rows the skill holds.
DRAFT_WAITING = "draft_waiting"  # the open draft has waited past DRAFT_WAITING_DAYS
DRAFT_EVIDENCE_GONE = "draft_evidence_gone"  # the open draft names a row that is gone
UNKNOWN_OPERATION = "unknown_operation"  # the published text names an op this build lacks
# The skill a fork was copied from serves a hash that is neither the one forked nor the
# fork's own, or serves nothing. Answered only where the caller may read the original.
FORK_ORIGINAL_CHANGED = "fork_original_changed"
FORK_ORIGINAL_GONE = "fork_original_gone"

# The sessions a ledger row carries when its request named none: `-` for a request
# with no `session_id`, the empty string for one that sent it blank.
NO_SESSION = frozenset({"-", ""})
# The states of a revision whose text a reader was served at some time.
_WAS_PUBLISHED = (PUBLISHED, SUPERSEDED, WITHDRAWN)

_STALE_SENTENCE = {
    DRAFT_WAITING: f"A draft has waited for review for more than {DRAFT_WAITING_DAYS} days.",
    DRAFT_EVIDENCE_GONE: (
        "A draft names evidence that no longer exists, so it cannot be published. Save it "
        "again without that evidence."
    ),
    UNKNOWN_OPERATION: "The published revision names an operation this server does not serve.",
    FORK_ORIGINAL_CHANGED: "The skill this one was forked from now serves another revision.",
    FORK_ORIGINAL_GONE: "The skill this one was forked from is no longer published.",
}

# One group of the ledger's rows: `content_sha256`, `session_id`, `subject`, `consumer`,
# `transport`, `fetches`, `first_at` and `last_at`.
Group = Mapping[str, Any]


class Published(NamedTuple):
    """A revision that is or was published: its number, its hash, and when its first
    `publish` row was recorded."""

    revision: int
    content_sha256: str
    at: datetime


class Fetches(NamedTuple):
    """The fetches of one revision. `last_at` is None when only inspectors read it."""

    revision: int
    content_sha256: str
    sessions: int
    subjects: int
    last_at: datetime | None
    inspector_fetches: int


class SubjectFetches(NamedTuple):
    """One principal's reads of one revision over one transport, under one consumer."""

    subject: str
    revision: int
    transport: str
    consumer: str
    first_at: datetime
    last_at: datetime


def window_days(days: int, kept_days: int) -> int:
    """The days a report covers: `days`, or the days the ledger is kept when that is
    fewer. `kept_days` is 0 for a ledger kept forever."""
    return min(days, kept_days) if kept_days else days


def published(rows: Sequence[Row], state: SkillState) -> list[Published]:
    """The revisions of one skill that are or were published, lowest number first.
    Which revisions those are is the fold's answer (`state`); the time is the earliest
    `publish` row that names the revision's number and hash. A draft, a rejected
    revision and a void one are not answered, so no fetch is counted for them."""
    first: dict[tuple[int, str], datetime] = {}
    for row in rows:
        if row["act"] == PUBLISH:
            key = (int(row["revision"]), str(row["content_sha256"]))
            first[key] = min(first.get(key, row["at"]), row["at"])
    found = []
    for number, revision in sorted(state.revisions.items()):
        at = first.get((number, revision.content_sha256))
        if revision.state in _WAS_PUBLISHED and at is not None:
            found.append(Published(number, revision.content_sha256, at))
    return found


def hash_times(revisions: Sequence[Published]) -> dict[str, datetime]:
    """Each published hash and the time a fetch of it counts from: the second after
    the earliest `publish` of any revision that holds it. A `publish` row keeps its
    time in whole seconds, so a read in that second may be a writer's read of the
    draft; it is not counted, which keeps every count a lower bound."""
    since: dict[str, datetime] = {}
    for revision in revisions:
        counted_from = revision.at + timedelta(seconds=1)
        since[revision.content_sha256] = min(
            since.get(revision.content_sha256, counted_from), counted_from
        )
    return since


def by_hash(groups: Sequence[Group]) -> dict[str, list[Group]]:
    """The ledger's groups under the hash each one answered."""
    found: dict[str, list[Group]] = {}
    for group in groups:
        found.setdefault(str(group["content_sha256"]), []).append(group)
    return found


def _revision_of(revisions: Sequence[Published]) -> dict[str, int]:
    # Lowest number first, so of two revisions that hold one hash the higher names it:
    # the ledger keeps the hash a read answered, never the number.
    return {revision.content_sha256: revision.revision for revision in revisions}


def counts(
    groups: Mapping[str, Sequence[Group]],
    revisions: Sequence[Published],
    inspectors: Collection[str],
) -> list[Fetches]:
    """One entry for each of `revisions` whose hash a group names, highest number
    first. A session and a principal are counted once a revision, whatever the
    transport; a row with no session counts its principal only. An inspector's reads
    are summed apart and count neither."""
    found = []
    for sha, number in _revision_of(revisions).items():
        rows = groups.get(sha, ())
        if not rows:
            continue
        counted = [g for g in rows if g["consumer"] not in inspectors]
        found.append(
            Fetches(
                revision=number,
                content_sha256=sha,
                sessions=len({g["session_id"] for g in counted} - NO_SESSION),
                subjects=len({g["subject"] for g in counted}),
                last_at=max((g["last_at"] for g in counted), default=None),
                inspector_fetches=sum(
                    int(g["fetches"]) for g in rows if g["consumer"] in inspectors
                ),
            )
        )
    return sorted(found, key=lambda f: -f.revision)


def subjects(
    groups: Mapping[str, Sequence[Group]], revisions: Sequence[Published]
) -> list[SubjectFetches]:
    """Who read each of `revisions`, one entry a principal, revision, transport and
    consumer, with the first and the last read. An inspector's reads are entries too,
    told apart by `consumer`. Highest revision first, then by principal."""
    spans: dict[tuple[str, int, str, str], tuple[datetime, datetime]] = {}
    for sha, number in _revision_of(revisions).items():
        for g in groups.get(sha, ()):
            key = (str(g["subject"]), number, str(g["transport"]), str(g["consumer"]))
            first, last = spans.get(key, (g["first_at"], g["last_at"]))
            spans[key] = (min(first, g["first_at"]), max(last, g["last_at"]))
    ordered = sorted(spans.items(), key=lambda kv: (-kv[0][1], kv[0][0], kv[0][2], kv[0][3]))
    return [SubjectFetches(*key, *span) for key, span in ordered]


def fork_code(forked_sha: str, compared_sha: str, original_sha: str) -> str:
    """The stale code of a fork, empty when it has none. `forked_sha` is the hash the
    fork copied, `compared_sha` the hash of the fork's revision that is compared, and
    `original_sha` the hash the original serves, empty when it serves nothing. A fork
    whose text was brought level with its original has no code, and neither has one
    whose original serves the forked text again."""
    if not original_sha:
        return FORK_ORIGINAL_GONE
    if original_sha not in (forked_sha, compared_sha):
        return FORK_ORIGINAL_CHANGED
    return ""


def drafts_checked(cited: Mapping[str, Sequence[Any]]) -> tuple[list[str], int]:
    """The drafts whose evidence one report checks, and how many it does not. `cited`
    holds the evidence entries of each skill's open draft, by the skill's name. The
    drafts that cite any are taken whole, in the order of the names, until the next
    one's entries would pass `EVIDENCE_CHECKS_MAX`: that draft and every later one
    with evidence are counted and not checked."""
    names = sorted(name for name, entries in cited.items() if entries)
    taken: list[str] = []
    entries = 0
    for at, name in enumerate(names):
        if entries + len(cited[name]) > EVIDENCE_CHECKS_MAX:
            return taken, len(names) - at
        entries += len(cited[name])
        taken.append(name)
    return taken, 0


def stale_codes(
    state: SkillState,
    *,
    writer: bool,
    unknown_operation: bool,
    now: datetime,
    fork: str = "",
    evidence_gone: bool = False,
) -> list[str]:
    """The stale codes of one skill. `draft_waiting` and `draft_evidence_gone` are a
    writer's to read, as the draft is. `evidence_gone` says the open draft names a row
    that no longer exists. `fork` is the skill's `fork_code`. A skill nobody fetched
    has no code for that: a copy pulled to disk is read without a fetch."""
    codes = []
    if writer and state.open_draft:
        saved = state.revisions[state.open_draft].row["at"]
        if now - saved > timedelta(days=DRAFT_WAITING_DAYS):
            codes.append(DRAFT_WAITING)
        if evidence_gone:
            codes.append(DRAFT_EVIDENCE_GONE)
    if unknown_operation:
        codes.append(UNKNOWN_OPERATION)
    if fork:
        codes.append(fork)
    return codes


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"


def skill_statement(
    fetches: Sequence[Fetches], codes: Sequence[str], window: int, *, cut: bool
) -> str:
    """What the counts of one skill say: a sentence for each revision that was fetched,
    or the one sentence of a skill that was not, then a sentence for each stale code
    this build has words for. `cut` says the read that looked for the skill's hashes
    stopped at `FETCH_GROUPS_MAX`: a skill with no fetch among the groups read may hold
    an older one in the window, so it is not said to have none."""
    within = f"in the last {_count(window, 'day')}"
    said = []
    for f in fetches:
        if not f.subjects:
            continue
        by = f"at least {_count(f.subjects, 'principal')}"
        if f.sessions:
            by = f"at least {_count(f.sessions, 'session')} of {by}"
        said.append(f"Revision {f.revision} was fetched by {by} {within}.")
    if not said:
        none = f"Not fetched from Loom {within}."
        if cut:
            none = (
                f"No fetch is among the {FETCH_GROUPS_MAX:,} ledger rows read, the most "
                f"recent, so an older fetch {within} may exist."
            )
        said.append(
            f"{none} A copy pulled to a folder is read without a fetch, so the skill may "
            "still be read from one."
        )
    said += [_STALE_SENTENCE[code] for code in codes if code in _STALE_SENTENCE]
    return " ".join(said)


def report_statement(
    *,
    days: int,
    kept_days: int,
    listed: int,
    cut: bool,
    forks_unreadable: int = 0,
    forks_over_cap: int = 0,
    evidence_unchecked: int = 0,
) -> str:
    """What every count of a report means, and what the report cannot see. `listed` is
    how many of the namespace's skills a session's listing may carry; `cut` says the
    ledger read stopped at `FETCH_GROUPS_MAX`. `forks_unreadable` and `forks_over_cap`
    count the reported forks that were not compared with their original: the caller
    may not read its namespace, or it is past `FORK_NAMESPACES_MAX`.
    `evidence_unchecked` counts the open drafts whose evidence was not checked, past
    `EVIDENCE_CHECKS_MAX` entries. No sentence names a namespace or a skill."""
    window = window_days(days, kept_days)
    said = [
        f"Counts cover the last {_count(window, 'day')} and are lower bounds: the request "
        "ledger can drop a row, so each number reads as at least that many.",
        "Loom does not record which sessions were shown the listing: a fetch counts a "
        "session that asked for the skill's text.",
        f"A session's listing can carry {_count(listed, 'skill')} of this namespace: it "
        "takes one skill of each namespace in turn, each namespace's by name.",
    ]
    if window < days:
        said.append(
            f"Fetches are kept for {_count(kept_days, 'day')}, so older ones are not counted."
        )
    if cut:
        said.append(
            f"The ledger read stopped at {FETCH_GROUPS_MAX:,} rows, the most recent, so "
            "older fetches in the window are not counted."
        )
    if forks_unreadable:
        said.append(
            "Forks whose original is in a namespace this token cannot read are not "
            f"compared with it: {forks_unreadable:,}."
        )
    if forks_over_cap:
        said.append(
            f"A report compares the forks of at most {FORK_NAMESPACES_MAX} original "
            "namespaces, in the order of the forks' names; forks not compared for that: "
            f"{forks_over_cap:,}."
        )
    if evidence_unchecked:
        were = "draft was" if evidence_unchecked == 1 else "drafts were"
        said.append(
            f"{evidence_unchecked:,} {were} not checked for evidence that is gone: a report "
            f"checks at most {EVIDENCE_CHECKS_MAX:,} entries."
        )
    return " ".join(said)
