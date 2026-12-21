"""`run.revision_runs`: the revisions of one item that reads were served, from the read
record, each with the runs that read it, from the run rows of the namespaces the call
may read."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now as _now
from server.core.errors import ValidationError
from server.knowledge.app import reports as reports_app
from server.knowledge.app.readable import readable_namespaces
from server.memory.app import receipt_reads
from server.memory.domain.read_receipts import RevisionCounts, RunTally
from server.settings import settings
from server.tasks.api.models_revision import (
    RunRevisionRunsFlag,
    RunRevisionRunsInput,
    RunRevisionRunsListedRun,
    RunRevisionRunsOutput,
    RunRevisionRunsReport,
    RunRevisionRunsReports,
    RunRevisionRunsRevision,
)
from server.tasks.domain.reliance import Revision
from server.tasks.domain.revision_outcomes import (
    FLAG_TITLES,
    PAIR_CAP,
    REPORT_NAMES_A_MIRRORED_COPY,
    REPORT_NAMES_NO_ITEM,
    REPORT_NOT_FOUND,
    REPORTS_READ,
    RUNS_LISTED,
    Entry,
    ListedRun,
    OpenedReport,
    ReportRef,
    RevisionReports,
    answer_statement,
    entries_of,
    iso_ms,
    listed_runs,
    names_listed_revision,
    names_listed_version,
    no_item_statement,
    report_counts,
    revision_flags,
    revision_name,
    revision_statement,
    rows_by_label,
    run_outcomes,
    version_of,
    window_of,
    written_at,
)
from server.tasks.store import runs as runs_store


def _listed(run: ListedRun) -> RunRevisionRunsListedRun:
    return RunRevisionRunsListedRun(
        namespace=run.namespace,
        run_id=run.run_id,
        status=run.status,
        grade=run.grade,
        grade_source=run.grade_source,
        graded_at=iso_ms(run.graded_at) if run.graded_at else "",
        duration_ms=run.duration_ms,
        reported=run.reported,
    )


def _revision(
    input: RunRevisionRunsInput,
    entry: Entry,
    counts: RevisionCounts,
    tally: RunTally | None,
    by_label: Mapping[str, Mapping[str, Any]],
    reports: RevisionReports | None,
) -> RunRevisionRunsRevision:
    """One entry of the answer: its reads from `counts`, its runs from `tally` (None
    when no run read it), its listed runs from `by_label`, the run rows read by id, and
    the problem reports that name it from `reports` (None when they were not read or
    cannot name the entry)."""
    kind, revision = input.kind, entry.revision
    listed = listed_runs(kind, input.namespace, tally.listed if tally else (), by_label)
    written = written_at(kind, revision)
    written_text = iso_ms(written) if written else None
    first, last = iso_ms(counts.first_served), iso_ms(counts.last_served)
    runs = run_outcomes(kind, tally)
    return RunRevisionRunsRevision(
        versions=[str(v) for v in revision.versions] if revision else [],
        written_at=written_text,
        comparable=bool(revision and revision.versions),
        revision_recorded=revision is not None,
        first_served_at=first,
        last_served_at=last,
        receipts=counts.receipts,
        unlabelled_receipts=counts.unlabelled,
        runs=runs.runs,
        runs_readable=runs.readable,
        grades=runs.grades,
        reported=runs.reported,
        retrieved_only=runs.retrieved_only,
        reliance_unknown=runs.reliance_unknown,
        runs_elsewhere=runs.elsewhere,
        runs_ambiguous=runs.ambiguous,
        reports=RunRevisionRunsReports(
            open=reports.open, closed=reports.closed, ids=list(reports.ids)
        )
        if reports
        else None,
        resolved_reports=list(reports.resolved) if reports else None,
        flags=[
            RunRevisionRunsFlag(code=code, title=FLAG_TITLES[code])
            for code in revision_flags(runs, reports)
        ],
        runs_listed=[_listed(run) for run in listed],
        session_runs=counts.session_runs,
        readers=counts.readers,
        statement=revision_statement(
            revision_name(kind, revision, written_text),
            receipts=counts.receipts,
            readers=counts.readers,
            first_served_at=first,
            last_served_at=last,
            runs=runs,
            session_runs=counts.session_runs,
            unlabelled_receipts=counts.unlabelled,
            reports=reports,
        ),
    )


async def _runs_of(
    ch: Any,
    input: RunRevisionRunsInput,
    window: tuple[datetime, datetime],
    listed: Sequence[Entry],
    run_namespaces: Sequence[str],
) -> tuple[dict[int, RunTally], dict[str, Mapping[str, Any]]]:
    """The run tally of each listed entry by its number, and the run rows of the labels
    the tallies list, by label. The tally counts every label in one statement, so `runs`
    and the counts that sum to it are of one moment; the rows are read by id for the
    listed labels alone."""
    since, until = window
    tallies = {
        row.rev: row
        for row in await receipt_reads.run_tally(
            ch,
            input.org,
            input.namespace,
            input.kind,
            input.key,
            since=since,
            until=until,
            groups=[entry.pairs for entry in listed],
            run_namespaces=run_namespaces,
            listed=RUNS_LISTED,
        )
    }
    labels = sorted({label for row in tallies.values() for label in row.listed})
    rows = await runs_store.runs_by_id(ch, input.org, run_namespaces, labels, key=input.key)
    return tallies, rows_by_label(rows)


async def _report_named(input: RunRevisionRunsInput) -> tuple[dict[str, Any] | None, str]:
    """The report the call names, as `knowledge.reports.get` reads it for this caller,
    and why it opens no item (empty when it opens one). A report that does not exist,
    one the caller may not read and one whose target address the caller may not know
    are one answer with no row."""
    read = await reports_app.report_for_reader(input.org, input.namespace, input.report_id)
    if read is None or not read.known:
        return None, REPORT_NOT_FOUND
    if not read.row["target_kind"]:
        return read.row, REPORT_NAMES_NO_ITEM
    # A mirrored copy has no read record here, and the namespace's own document at the
    # same address never stands in for it.
    if read.row["target_copy"]:
        return read.row, REPORT_NAMES_A_MIRRORED_COPY
    return read.row, ""


def _opened(row: Mapping[str, Any], revisions: Sequence[Revision | None]) -> OpenedReport:
    """The report an answer was opened from, with whether it names one of `revisions`
    and whether one of them holds its version."""
    version = int(row["target_version"])
    return OpenedReport(
        str(row["report_id"]),
        str(row["state"]),
        str(version) if version else "",
        str(row["resolution_revision"]),
        names_listed_revision(revisions, version, str(row["target_sha256"])),
        names_listed_version(revisions, version),
    )


def _report(opened: OpenedReport | None) -> RunRevisionRunsReport | None:
    if opened is None:
        return None
    return RunRevisionRunsReport(
        report_id=opened.report_id,
        state=opened.state,
        target_version=opened.version,
        resolution_revision=opened.resolved_by,
    )


async def _report_refs(ch: Any, input: RunRevisionRunsInput) -> list[ReportRef] | None:
    """What each problem report on the item states, newest filed first, one more than
    an answer counts; None when the caller is no admin of the namespace or the item is
    a skill. A failed read raises: no answer counts zero reports for it."""
    rows = await reports_app.reports_on_item(
        input.org, input.namespace, input.kind, input.key, limit=REPORTS_READ + 1, ch=ch
    )
    if rows is None:
        return None
    return [
        ReportRef(
            str(row["report_id"]),
            str(row["state"]),
            int(row["target_version"]),
            str(row["target_sha256"]),
            version_of(str(row["resolution_revision"])),
        )
        for row in rows
    ]


async def handle_run_revision_runs(input: RunRevisionRunsInput) -> RunRevisionRunsOutput:
    """The revisions of the item that served reads held in the window, each with its
    reads, readers and runs. Two reads of the item's range of the record (its pairs,
    then the exact counts of the listed entries), then, when a listed entry was read
    under a run, the run tally and the rows of the runs it lists. A failed read fails
    the op: no answer carries zeros for a read that failed.

    A call that names a report reads the report first and answers for the memory key or
    the document it is about; a report that opens no item is answered with its reason
    and no read of the record."""
    # Each named run namespace is checked as a read of its own before any read, so a
    # refusal does not depend on what the record holds, or on the report.
    run_namespaces = await readable_namespaces(input.org, input.namespace, input.run_namespaces)
    window = window_of(input.since, input.until, _now(), settings.retention_read_receipts_days)
    if isinstance(window, str):
        raise ValidationError(window)
    report: dict[str, Any] | None = None
    if input.report_id:
        report, reason = await _report_named(input)
        if report is None or reason:
            opened = OpenedReport(report["report_id"], report["state"]) if report else None
            return RunRevisionRunsOutput(
                found=False,
                kind="",
                key="",
                report=_report(opened),
                reason=reason,
                since=iso_ms(window[0]),
                until=iso_ms(window[1]),
                statement=no_item_statement(reason, opened),
            )
        input = input.model_copy(
            update={"kind": report["target_kind"], "key": report["target_key"]}
        )
    return await _item_answer(input, run_namespaces, window, report)


async def _item_answer(
    input: RunRevisionRunsInput,
    run_namespaces: Sequence[str],
    window: tuple[datetime, datetime],
    report: Mapping[str, Any] | None,
) -> RunRevisionRunsOutput:
    """The answer for the item `input` names by kind and key; `report` is the report
    the call was opened from, None for a call that named the item."""
    since, until = window
    ch = get_client()
    item = (input.org, input.namespace, input.kind, input.key)
    # Refused to narrowed tokens (in neither SCOPED_OPS nor NARROW_SAFE_OPS): an item's
    # receipts count reads other users made.
    pairs = await receipt_reads.revision_pairs(
        ch, *item, since=since, until=until, limit=PAIR_CAP + 1
    )
    # Past the cap the oldest served pairs are left out and the total is not known.
    cut = len(pairs) > PAIR_CAP
    entries = entries_of(pairs[:PAIR_CAP])
    listed = entries[: input.limit]
    counts: dict[int, RevisionCounts] = {}
    if listed:
        counts = {
            row.rev: row
            for row in await receipt_reads.revision_counts(
                ch, *item, since=since, until=until, groups=[entry.pairs for entry in listed]
            )
        }
    # An entry whose receipts expired or were erased between the two reads has no row:
    # it is left out, and with none left nothing is found.
    kept = [(n, entry) for n, entry in enumerate(listed, start=1) if n in counts]
    revisions = [entry.revision for _, entry in kept]
    # Read for an admin of the namespace alone; with no entry kept every report counts
    # as naming no listed revision.
    reports = report_counts(revisions, await _report_refs(ch, input))
    opened = _opened(report, revisions) if report else None
    since_text, until_text = iso_ms(since), iso_ms(until)
    tallies: dict[int, RunTally] = {}
    by_label: dict[str, Mapping[str, Any]] = {}
    if any(counts[n].runs for n, _ in kept):
        tallies, by_label = await _runs_of(ch, input, window, listed, run_namespaces)
    present = [entry for _, entry in kept] + entries[len(listed) :] if kept else []
    more = bool(kept) and len(entries) > input.limit
    cut = bool(kept) and cut
    return RunRevisionRunsOutput(
        found=bool(kept),
        kind=input.kind,
        key=input.key,
        report=_report(opened),
        since=since_text,
        until=until_text,
        revisions=[
            _revision(input, entry, counts[n], tallies.get(n), by_label, tied)
            for (n, entry), tied in zip(kept, reports.revisions, strict=True)
        ],
        revisions_total=None if cut else len(present),
        truncated=cut or more,
        reports_on_other_revisions=reports.other,
        reports_truncated=reports.truncated,
        statement=answer_statement(
            input.kind,
            since_text,
            until_text,
            recorded=sum(1 for entry in present if entry.revision is not None),
            unrecorded=any(entry.revision is None for entry in present),
            cut=cut,
            more_than=input.limit if more else None,
            reports_other=reports.other,
            reports_truncated=reports.truncated,
            report=opened,
        ),
    )
