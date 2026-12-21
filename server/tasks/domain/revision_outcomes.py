"""The revisions of one item that reads were served: which entry each pair of the read
record belongs to, the window a read covers, and the sentences that say the counts.

A revision is one content: versions that hold the same content are one revision, by the
function `run.reliance` uses (`revisions_of`). Reads whose revision the record does not
hold are one entry of their own, so every counted read is in exactly one entry.

`run_outcomes` reads one entry's runs from the row the tally statement returned for it:
the counts the answer prints, its flags and, through `revision_statement`, its sentences.

`report_counts` ties each problem report on the item to the listed revision it names, by
what the report states: the content hash it stored, else its version. A report is never
tied through its run, which may have read other items.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from server.core.datetimes import to_naive_utc
from server.knowledge.domain.reports import FINAL_STATES
from server.memory.domain.read_receipts import MEMORY, RunTally, ServedPair
from server.tasks.domain.reliance import Revision, revisions_of

# The served pairs one read takes for an item.
# not a setting: 512 pairs of a 20-digit version and a 64-character hash fit one bound parameter
PAIR_CAP = 512
DEFAULT_WINDOW_DAYS = 30  # not a setting: the default of an input
# A memory version inside these bounds is the write time of its row in nanoseconds
# (2001 to 2096), as the curation reads a version. A document's and a skill's version is
# a revision number, far below.
WRITE_TIME_MIN_NS = 10**18  # not a setting: the nanosecond clock's range
WRITE_TIME_END_NS = 4 * 10**18  # not a setting: the nanosecond clock's range
# The first time a receipt's `ts` holds: an earlier bound cannot be bound as a DateTime.
EPOCH = datetime(1970, 1, 1)
# What a refused read of the run rows says narrows it: it reads the run rows of the
# namespaces the call names beside the item's receipts in the window.
RUNS_NARROW = "fewer run namespaces or a shorter window"
# The readable runs one revision lists.
# not a setting: it bounds the answer, and the ids of 50 revisions are one read by id
RUNS_LISTED = 50
# The failed runs that raise `repeated_failures`.
# not a setting: two failures are the fewest that repeat
REPEATED_FAILURES_MIN = 2
REPEATED_FAILURES = "repeated_failures"
PROBLEM_REPORTED = "problem_reported"
FLAG_TITLES = {
    REPEATED_FAILURES: (
        f"{REPEATED_FAILURES_MIN} or more runs that read this revision were graded fail"
    ),
    PROBLEM_REPORTED: "A problem report names this revision",
}
# The problem reports on one item that one answer counts, the newest filed first.
# not a setting: a bound on one answer, not a capacity
REPORTS_READ = 500
# The report ids one revision lists, in `reports.ids` and in `resolved_reports`.
# not a setting: a bound on one answer, not a capacity
REPORT_IDS_LISTED = 20
# Why an answer entered by a report lists no revision.
REPORT_NOT_FOUND = "report_not_found"
REPORT_NAMES_NO_ITEM = "report_names_no_item"
REPORT_NAMES_A_MIRRORED_COPY = "report_names_a_mirrored_copy"


class Entry(NamedTuple):
    """One element of the answer: a revision with the (version, content hash) pairs of
    the record that belong to it, or the unrecorded entry (`revision` None)."""

    revision: Revision | None
    pairs: tuple[tuple[int, str], ...]
    last_served: datetime


def entries_of(pairs: Iterable[ServedPair]) -> list[Entry]:
    """Each pair in exactly one entry, the entries last served first, then highest
    version first, a recorded revision before the unrecorded entry.

    A pair with a hash belongs to the revision of that hash. A pair with a version and
    no hash belongs to the one revision that lists the version, is a revision of its own
    when none does, and is unrecorded when two or more list it. A pair with neither is
    unrecorded."""
    rows = list(pairs)
    revisions = revisions_of((pair.sha256, pair.version, False) for pair in rows)
    by_hash = {revision.sha256: revision for revision in revisions if revision.sha256}
    # A hashless revision holds the one version no hashed revision lists.
    alone = {revision.versions[0]: revision for revision in revisions if not revision.sha256}
    listing: dict[int, list[Revision]] = {}
    for revision in by_hash.values():
        for version in revision.versions:
            listing.setdefault(version, []).append(revision)

    def owner(pair: ServedPair) -> Revision | None:
        if pair.sha256:
            return by_hash[pair.sha256]
        if not pair.version:
            return None
        if pair.version in alone:
            return alone[pair.version]
        holders = listing[pair.version]
        return holders[0] if len(holders) == 1 else None

    held: dict[Revision | None, list[ServedPair]] = {}
    for pair in rows:
        held.setdefault(owner(pair), []).append(pair)
    entries = [
        Entry(
            revision,
            tuple((pair.version, pair.sha256) for pair in group),
            max(pair.last_served for pair in group),
        )
        for revision, group in held.items()
    ]
    return sorted(
        entries,
        key=lambda e: (
            e.last_served,
            max(e.revision.versions, default=0) if e.revision else 0,
            e.revision is not None,
        ),
        reverse=True,
    )


def written_at(kind: str, revision: Revision | None) -> datetime | None:
    """When a memory revision was written: the time its lowest version encodes. None
    when that version is no write time, and for a document or a skill, whose versions
    are revision numbers."""
    if kind != MEMORY or revision is None or not revision.versions:
        return None
    lowest = revision.versions[0]
    if not WRITE_TIME_MIN_NS <= lowest < WRITE_TIME_END_NS:
        return None
    return EPOCH + timedelta(microseconds=lowest // 1000)


def window_of(
    since: datetime | None, until: datetime | None, now: datetime, max_days: int
) -> tuple[datetime, datetime] | str:
    """The window a read covers, as naive UTC whole seconds, or the reason it is refused.

    `until` unset or later than `now` is `now`; `since` unset is DEFAULT_WINDOW_DAYS
    before `until`. A window spans at most `max_days`, the days a read receipt is kept
    (`retention_read_receipts_days`). A receipt's time is a whole second: `since` starts
    at its second, and an `until` inside a second ends after it."""
    out_of_range = "since and until must be dates between 1970 and 9999"
    try:
        end = min(to_naive_utc(until) or now, now)
        start = to_naive_utc(since) or end - timedelta(days=DEFAULT_WINDOW_DAYS)
    except OverflowError:  # an offset or the default span takes a bound out of the calendar
        return out_of_range
    if start < EPOCH:
        return out_of_range
    if start >= end:
        return "since must be before until and before now"
    if end - start > timedelta(days=max_days):
        return (
            f"the window spans at most {max_days} days, as long as a read receipt is"
            " kept; shorten it"
        )
    start = start.replace(microsecond=0)
    if end.microsecond:
        end = end.replace(microsecond=0) + timedelta(seconds=1)
    return start, end


def iso_ms(value: datetime) -> str:
    """A UTC time as an answer prints it: ISO 8601 to the millisecond, ending in "Z"."""
    return value.replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"


def counted(n: int, noun: str) -> str:
    """`n` with its noun in the singular or the plural: "1 read", "3 reads"."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def revision_name(kind: str, revision: Revision | None, written: str | None) -> str:
    """The sentence that names an entry: by its write time, its lowest version, or what
    the record lacks. `written` is the entry's `written_at` as the answer prints it."""
    if revision is None:
        return "Reads whose revision was not recorded."
    if not revision.versions:
        return (
            "Held by its content alone: the record has no version for it, so it cannot be"
            " named in a comparison."
        )
    if written:
        return f"Written {written}."
    label = "Version" if kind == MEMORY else "Revision"
    return f"{label} {revision.versions[0]}."


class RunOutcomes(NamedTuple):
    """The runs that read one entry. `readable`, `elsewhere` and `ambiguous` sum to
    `runs`; `grades` holds the keys `pass`, `fail` and `ungraded`, which sum to
    `readable`; for a memory `reported`, `retrieved_only` and `reliance_unknown` sum to
    `readable`, and all three are None for a document and a skill. `flags` holds the
    codes of `FLAG_TITLES` the counts raise."""

    runs: int
    readable: int
    elsewhere: int
    ambiguous: int
    grades: dict[str, int]
    reported: int | None
    retrieved_only: int | None
    reliance_unknown: int | None
    flags: tuple[str, ...]


def run_outcomes(kind: str, tally: RunTally | None) -> RunOutcomes:
    """What the answer says of an entry's runs, from the row the tally returned for it;
    None is an entry no run read. Only a readable run takes a grade, so a failed run
    the call cannot read raises no flag."""
    if tally is None:
        tally = RunTally(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, ())
    memory = kind == MEMORY
    return RunOutcomes(
        runs=tally.runs,
        readable=tally.readable,
        elsewhere=tally.elsewhere,
        ambiguous=tally.ambiguous,
        grades={"pass": tally.passed, "fail": tally.failed, "ungraded": tally.ungraded},
        reported=tally.reported if memory else None,
        retrieved_only=tally.retrieved_only if memory else None,
        reliance_unknown=tally.reliance_unknown if memory else None,
        flags=(REPEATED_FAILURES,) if tally.failed >= REPEATED_FAILURES_MIN else (),
    )


class ListedRun(NamedTuple):
    """One readable run of an entry, as its row holds it. `reported` is whether its
    report names the item: None when the item is no memory or the row is stored outside
    the item's namespace, where a report cannot name it."""

    namespace: str
    run_id: str
    status: str
    grade: str
    grade_source: str
    graded_at: datetime | None
    duration_ms: int
    reported: bool | None


def rows_by_label(rows: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """The run rows read by id, by label, for the labels exactly one row holds. A label
    whose row was erased, or that a second namespace opened, since it was counted has no
    entry."""
    held: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        held.setdefault(str(row["run_id"]), []).append(row)
    return {label: found[0] for label, found in held.items() if len(found) == 1}


def listed_runs(
    kind: str, namespace: str, labels: Sequence[str], by_label: Mapping[str, Mapping[str, Any]]
) -> list[ListedRun]:
    """The run rows of `labels`, in their order, from `by_label` (`rows_by_label` of the
    run rows read by id, each with `names_key`). A label with no entry is left out."""
    listed = []
    for label in labels:
        row = by_label.get(label)
        if row is None:
            continue
        stored = str(row["namespace"])
        in_item_namespace = kind == MEMORY and stored == namespace
        listed.append(
            ListedRun(
                namespace=stored,
                run_id=label,
                status=str(row["status"]),
                grade=str(row["grade"]),
                grade_source=str(row["grade_source"]),
                graded_at=row["graded_at"],
                duration_ms=int(row["duration_ms"]),
                reported=bool(row["names_key"]) if in_item_namespace else None,
            )
        )
    return listed


class ReportRef(NamedTuple):
    """What a problem report states of its item: the version and the content hash its
    reporter was served (0 and empty when it named none) and the version that resolved
    it (0 while unresolved)."""

    report_id: str
    state: str
    version: int
    sha256: str
    resolved_by: int


class RevisionReports(NamedTuple):
    """The problem reports of one listed revision: how many name it, by state, with the
    ids of up to REPORT_IDS_LISTED of them, and how many it resolved with the ids of up
    to as many of those, each list newest filed first."""

    open: int
    closed: int
    ids: tuple[str, ...]
    resolved: tuple[str, ...]
    resolved_count: int


class ReportCounts(NamedTuple):
    """The problem reports on an item against its listed entries. `revisions` holds one
    element per entry, None for the unrecorded entry, which no report can name; `other`
    counts the reports that name no listed revision. `open` plus `closed` over
    `revisions`, plus `other`, equals the reports counted, at most REPORTS_READ. Every
    element and `other` are None, and `truncated` False, when the reports were not read."""

    revisions: tuple[RevisionReports | None, ...]
    other: int | None
    truncated: bool


def version_of(text: str) -> int:
    """A version stored as decimal text, 0 when the text holds none."""
    return int(text) if text.isascii() and text.isdigit() else 0


def _holders(revisions: Sequence[Revision | None]) -> dict[int, int | None]:
    """The position of the one revision that holds each version among its `versions`;
    None for a version two or more hold."""
    holders: dict[int, int | None] = {}
    for at, revision in enumerate(revisions):
        for version in revision.versions if revision else ():
            holders[version] = None if version in holders else at
    return holders


def report_counts(
    revisions: Sequence[Revision | None], reports: Sequence[ReportRef] | None
) -> ReportCounts:
    """Each report of `reports` (newest filed first; None when they were not read) under
    the one element of `revisions` it names, or under `other`.

    A report names the revision whose hash equals the hash it stored; else the one
    revision that holds its version; else none: a revision not listed, a version two
    listed revisions hold, or no revision at all. A report past REPORTS_READ is not
    counted and sets `truncated`. A revision lists a report it resolved when it alone
    holds the resolving version."""
    if reports is None:
        return ReportCounts(tuple(None for _ in revisions), None, False)
    by_hash = {r.sha256: at for at, r in enumerate(revisions) if r and r.sha256}
    holders = _holders(revisions)
    open_, closed = [0] * len(revisions), [0] * len(revisions)
    ids: list[list[str]] = [[] for _ in revisions]
    resolved: list[list[str]] = [[] for _ in revisions]
    other = 0
    for report in reports[:REPORTS_READ]:
        at = by_hash.get(report.sha256) if report.sha256 else None
        if at is None and report.version:
            at = holders.get(report.version)
        if at is None:
            other += 1
        else:
            (closed if report.state in FINAL_STATES else open_)[at] += 1
            ids[at].append(report.report_id)
        by = holders.get(report.resolved_by) if report.resolved_by else None
        if by is not None:
            resolved[by].append(report.report_id)
    return ReportCounts(
        tuple(
            RevisionReports(
                open_[at],
                closed[at],
                tuple(ids[at][:REPORT_IDS_LISTED]),
                tuple(resolved[at][:REPORT_IDS_LISTED]),
                len(resolved[at]),
            )
            if revision is not None
            else None
            for at, revision in enumerate(revisions)
        ),
        other,
        len(reports) > REPORTS_READ,
    )


def revision_flags(runs: RunOutcomes, reports: RevisionReports | None) -> tuple[str, ...]:
    """The codes of `FLAG_TITLES` an entry raises: its runs' flags, then
    `problem_reported` when a report in any state names it."""
    if reports is not None and reports.open + reports.closed:
        return (*runs.flags, PROBLEM_REPORTED)
    return runs.flags


def _report_sentences(reports: RevisionReports | None) -> list[str]:
    """The reports that name the revision and those it resolved, each when not zero."""
    if reports is None:
        return []
    parts = []
    named = reports.open + reports.closed
    if named:
        verb = "names" if named == 1 else "name"
        parts.append(
            f"{counted(named, 'problem report')} {verb} this revision: {reports.open} open,"
            f" {reports.closed} closed."
        )
    if reports.resolved_count:
        parts.append(f"This revision resolved {counted(reports.resolved_count, 'problem report')}.")
    return parts


def elsewhere_sentence(runs: int) -> str:
    """What an answer says of `runs` run labels, one or more, that no row read holds."""
    if runs == 1:
        return (
            "1 run is not shown: its row is in a namespace this call did not read, was"
            " erased, or was never opened."
        )
    return (
        f"{runs} runs are not shown: their rows are in a namespace this call did not read,"
        " were erased, or were never opened."
    )


def ambiguous_sentence(labels: int) -> str:
    """What an answer says of `labels` run labels that rows of two or more of the
    namespaces read hold."""
    return (
        f"{counted(labels, 'run label')} matched a run in more than one namespace read and"
        " took no grade."
    )


def session_runs_sentence(sessions: int) -> str:
    """What an answer says of `sessions` MCP sessions that read under their own run."""
    return (
        f"{counted(sessions, 'MCP session')} read it under the session's own run, which"
        " holds no grade."
    )


def _run_sentences(runs: RunOutcomes) -> list[str]:
    """One sentence for each count of `runs` that is not zero, then each flag's title."""
    parts = []
    if runs.readable:
        grades = runs.grades
        parts.append(
            f"{counted(runs.readable, 'run')} can be read here: {grades['pass']} graded"
            f" pass, {grades['fail']} graded fail, {grades['ungraded']} not graded."
        )
    if runs.reported or runs.retrieved_only:
        parts.append(
            f"Of the runs stored in its namespace, {runs.reported} reported relying on it"
            f" and {runs.retrieved_only} did not."
        )
    if runs.reliance_unknown:
        parts.append(
            f"{counted(runs.reliance_unknown, 'run')} stored in another namespace cannot"
            " report it: a report names keys of the run's own namespace."
        )
    if runs.elsewhere:
        parts.append(elsewhere_sentence(runs.elsewhere))
    if runs.ambiguous:
        parts.append(ambiguous_sentence(runs.ambiguous))
    parts.extend(f"{FLAG_TITLES[code]}." for code in runs.flags)
    return parts


def revision_statement(
    name: str,
    *,
    receipts: int,
    readers: int,
    first_served_at: str,
    last_served_at: str,
    runs: RunOutcomes,
    session_runs: int,
    unlabelled_receipts: int,
    reports: RevisionReports | None = None,
) -> str:
    """One entry's counts in sentences, after its `name` (`revision_name`). `reports` is
    None when the reports were not read or cannot name the entry."""
    parts = [
        name,
        f"The record holds {counted(receipts, 'read')} of it by {counted(readers, 'reader')},"
        f" from {first_served_at} to {last_served_at}.",
    ]
    if runs.runs:
        parts.append(f"{counted(runs.runs, 'run')} read it.")
    if session_runs:
        parts.append(session_runs_sentence(session_runs))
    if unlabelled_receipts:
        parts.append(f"{counted(unlabelled_receipts, 'read')} named no run.")
    return " ".join(parts + _run_sentences(runs) + _report_sentences(reports))


class OpenedReport(NamedTuple):
    """The problem report an answer was opened from, as the answer prints it: `version`
    and `resolved_by` are decimal text, empty when the report names none. `listed` says
    whether the report names a listed revision, as the counts tie it, and `version_held`
    whether a listed revision holds `version`."""

    report_id: str
    state: str
    version: str = ""
    resolved_by: str = ""
    listed: bool = False
    version_held: bool = False


def names_listed_revision(revisions: Sequence[Revision | None], version: int, sha256: str) -> bool:
    """Whether a report that stored `version` and `sha256` names one of `revisions`, by
    the rule of `report_counts`."""
    return report_counts(revisions, [ReportRef("", "", version, sha256, 0)]).other == 0


def names_listed_version(revisions: Iterable[Revision | None], version: int) -> bool:
    """Whether one of `revisions` holds `version` among its `versions`."""
    return bool(version) and any(r is not None and version in r.versions for r in revisions)


def report_statement(report: OpenedReport) -> str:
    """The sentences of an answer opened from `report`: the report, the version it names
    and whether the revision it names is listed, and the version that resolved it."""
    parts = [f"Opened from problem report {report.report_id} ({report.state})."]
    if not report.version:
        parts.append("It names no version.")
    elif not report.listed:
        parts.append(f"It names version {report.version}, which is not among the revisions listed.")
    elif report.version_held:
        parts.append(f"It names version {report.version}, listed here.")
    else:
        # Tied by its hash: the listed revision has the content, at other versions.
        parts.append(f"It names version {report.version}, whose content is listed here.")
    if report.resolved_by:
        parts.append(f"Version {report.resolved_by} resolved it.")
    return " ".join(parts)


def no_item_statement(reason: str, report: OpenedReport | None) -> str:
    """The sentence of an answer entered by a report that lists no revision: `reason` is
    REPORT_NOT_FOUND (`report` None), REPORT_NAMES_NO_ITEM or
    REPORT_NAMES_A_MIRRORED_COPY."""
    if report is None:
        return "No problem report with this id was found in this namespace."
    named = f"Problem report {report.report_id} ({report.state})"
    if reason == REPORT_NAMES_NO_ITEM:
        return f"{named} names no item, so no served revision can be listed for it."
    return f"{named} is about a mirrored copy, which has no read record in this namespace."


def answer_statement(
    kind: str,
    since: str,
    until: str,
    *,
    recorded: int,
    unrecorded: bool,
    cut: bool,
    more_than: int | None,
    reports_other: int | None = None,
    reports_truncated: bool = False,
    report: OpenedReport | None = None,
) -> str:
    """The answer's counts in sentences. `recorded` is the number of recorded revisions
    and `unrecorded` whether the unrecorded entry exists; neither means nothing was
    found. `cut` says the pairs passed PAIR_CAP; `more_than` is the answer's `limit`
    when there are more entries than it lists. `reports_other` and `reports_truncated`
    are the answer's report counts, None and False when the reports were not read;
    `report` is the report the answer was opened from."""
    parts = _record_sentences(
        kind, since, until, recorded=recorded, unrecorded=unrecorded, cut=cut, more_than=more_than
    )
    if reports_other:
        verb = "names" if reports_other == 1 else "name"
        parts.append(
            f"{counted(reports_other, 'problem report')} on this item {verb} no revision"
            " listed here."
        )
    if reports_truncated:
        parts.append(f"Only the newest {REPORTS_READ} problem reports on this item were read.")
    if report is not None:
        parts.append(report_statement(report))
    return " ".join(parts)


def _record_sentences(
    kind: str,
    since: str,
    until: str,
    *,
    recorded: int,
    unrecorded: bool,
    cut: bool,
    more_than: int | None,
) -> list[str]:
    """What the record holds of the item in the window, in sentences."""
    if not recorded and not unrecorded:
        return [
            f"No served read of this {kind} is on record from {since} to {until}. An item"
            " that was never served and one that does not exist answer alike."
        ]
    if cut:
        parts = [
            f"The record holds reads of more revisions of this {kind} from {since} to"
            f" {until} than one read takes: the oldest are left out and the total is not"
            " known."
        ]
    elif recorded:
        parts = [
            f"The record holds reads of {counted(recorded, 'revision')} of this {kind}"
            f" from {since} to {until}."
        ]
    else:
        parts = [f"The record holds reads of this {kind} from {since} to {until}."]
    if unrecorded:
        parts.append("Some reads recorded no revision; they are one entry.")
    if more_than is not None:
        parts.append(f"The {more_than} served most recently are listed.")
    return parts
