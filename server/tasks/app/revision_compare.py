"""`run.compare_revisions`: two revisions of one item compared by the runs each was
served, from the read record and the run rows of the namespaces the call may read."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now as _now
from server.core.errors import ValidationError
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.app.suite_results import sets_for_contents
from server.memory.app import receipt_reads
from server.memory.domain.read_receipts import MEMORY, ComparedRuns, RunsCost
from server.settings import settings
from server.tasks.api.models_revision import (
    RunCompareRevisionsCost,
    RunCompareRevisionsInput,
    RunCompareRevisionsInterval,
    RunCompareRevisionsOutput,
    RunCompareRevisionsSide,
    RunCompareRevisionsSideValues,
    RunCompareRevisionsSuite,
    RunCompareRevisionsSuiteCounts,
    RunCompareRevisionsValue,
    RunCompareRevisionsValues,
)
from server.tasks.domain.revision_comparison import (
    BASELINE,
    COMPARED,
    COST_NOT_INCLUDED,
    SHARED_PREPARATION,
    SUITES_NOTE,
    TASK_SET_FIELDS,
    VALUES_LISTED,
    Side,
    SuiteCounts,
    SuiteSets,
    comparison,
    missing_statement,
    named_revisions,
    stored_hash,
    suite_sets,
)
from server.tasks.domain.revision_outcomes import PAIR_CAP, entries_of, iso_ms, window_of


def _side(side: Side) -> RunCompareRevisionsSide:
    interval = side.pass_share_interval
    return RunCompareRevisionsSide(
        versions=[str(v) for v in side.versions],
        runs=side.runs,
        grades=side.grades,
        pass_share=side.pass_share,
        pass_share_interval=RunCompareRevisionsInterval(low=interval[0], high=interval[1])
        if interval
        else None,
        reported=side.reported,
        retrieved_only=side.retrieved_only,
        reliance_unknown=side.reliance_unknown,
        duration_ms_p50=side.duration_ms_p50,
        duration_ms_p90=side.duration_ms_p90,
        runs_without_duration=side.runs_without_duration,
        values=RunCompareRevisionsSideValues(
            **{
                field: RunCompareRevisionsValues(
                    top=[
                        RunCompareRevisionsValue(value=value, runs=runs)
                        for value, runs in side.top[field]
                    ],
                    other=side.other[field],
                )
                for field in TASK_SET_FIELDS
            }
        ),
        runs_examined=side.runs_examined,
        runs_elsewhere=side.runs_elsewhere,
        runs_ambiguous=side.runs_ambiguous,
        session_runs=side.session_runs,
        cost=RunCompareRevisionsCost(**side.cost._asdict()),
    )


def _suite(entry: SuiteSets) -> RunCompareRevisionsSuite:
    def counts(side: SuiteCounts | None) -> RunCompareRevisionsSuiteCounts | None:
        return None if side is None else RunCompareRevisionsSuiteCounts(**side._asdict())

    return RunCompareRevisionsSuite(
        suite=entry.suite,
        revision=entry.revision,
        baseline=counts(entry.baseline),
        compared=counts(entry.compared),
    )


def _not_found(
    input: RunCompareRevisionsInput,
    window: tuple[datetime, datetime],
    held: Sequence[bool],
    cut: bool,
) -> RunCompareRevisionsOutput:
    """The answer when the record holds no read of a named version: `held` says, for
    the baseline and the compared version, whether it holds one."""
    named = ((BASELINE, input.baseline), (COMPARED, input.compared))
    missing = [side for side, has in zip(named, held, strict=True) if not has]
    return RunCompareRevisionsOutput(
        found=False,
        kind=input.kind,
        key=input.key,
        since=iso_ms(window[0]),
        until=iso_ms(window[1]),
        missing=[name for name, _ in missing],
        truncated=cut,
        cost_not_included=list(COST_NOT_INCLUDED),
        shared_preparation=SHARED_PREPARATION,
        statement=missing_statement([int(version) for _, version in missing], cut),
    )


async def handle_run_compare_revisions(
    input: RunCompareRevisionsInput,
) -> RunCompareRevisionsOutput:
    """The runs served the baseline revision alone and the compared revision alone,
    counted. Two reads of the item's range of the record (its pairs, then the exact
    counts of the two revisions), then, when either was read under a run, one read that
    joins their run labels to the run rows of the namespaces read and, when a side holds
    a run, one that joins those run rows to the turns of their sessions. For a memory,
    an administrator of its namespace is also answered the regression suites' result
    sets of the two contents. A failed read fails the op: no answer carries zeros, an
    unknown cost or no suites for a read that failed."""
    # Each named run namespace is checked as a read of its own before any read, so a
    # refusal does not depend on what the record holds.
    run_namespaces = await readable_namespaces(input.org, input.namespace, input.run_namespaces)
    window = window_of(input.since, input.until, _now(), settings.retention_read_receipts_days)
    if isinstance(window, str):
        raise ValidationError(window)
    since, until = window
    ch = get_client()
    item = (input.org, input.namespace, input.kind, input.key)
    # Refused to narrowed tokens (in neither SCOPED_OPS nor NARROW_SAFE_OPS): an item's
    # receipts count reads other users made.
    pairs = await receipt_reads.revision_pairs(
        ch, *item, since=since, until=until, limit=PAIR_CAP + 1
    )
    # Past the cap the oldest served pairs are left out.
    cut = len(pairs) > PAIR_CAP
    named = named_revisions(entries_of(pairs[:PAIR_CAP]), int(input.baseline), int(input.compared))
    if named.refusal:
        raise ValidationError(named.refusal)
    baseline, compared = named.baseline, named.compared
    if baseline is None or compared is None:
        return _not_found(input, window, (baseline is not None, compared is not None), cut)
    groups = [baseline.pairs, compared.pairs]
    counts = {
        row.rev: row
        for row in await receipt_reads.revision_counts(
            ch, *item, since=since, until=until, groups=groups
        )
    }
    # A revision whose receipts expired or were erased between the two reads has no row:
    # the record no longer holds it.
    if len(counts) < len(groups):
        return _not_found(input, window, (1 in counts, 2 in counts), cut)
    rows: list[ComparedRuns] = []
    costs: list[RunsCost] = []
    if any(row.runs for row in counts.values()):
        task_set = input.task_set.model_dump()
        rows = await receipt_reads.run_comparison(
            ch,
            *item,
            since=since,
            until=until,
            groups=groups,
            run_namespaces=run_namespaces,
            task_set=task_set,
            listed=VALUES_LISTED,
        )
        # Cost is read for the sides' runs alone, under `viewer`, the role that reads a
        # run's cost on `run.get`. With no run on either side no turn is read.
        if any(row.runs for row in rows if row.served in (1, 2)):
            costs = await receipt_reads.runs_cost(
                ch,
                *item,
                since=since,
                until=until,
                groups=groups,
                run_namespaces=run_namespaces,
                task_set=task_set,
                now=_now(),
            )
    suites = None
    if input.kind == MEMORY:
        hashes = (stored_hash(baseline), stored_hash(compared))
        # None to a caller who is not an administrator of the item's namespace: the
        # answer then says nothing of result sets, not that none exists.
        sets = await sets_for_contents(
            input.org, input.namespace, input.key, {sha256 for sha256 in hashes if sha256}, ch=ch
        )
        if sets is not None:
            suites = suite_sets(sets, hashes)
    answer = comparison(
        input.kind,
        (baseline.versions, compared.versions),
        rows,
        (counts[1].session_runs, counts[2].session_runs),
        cut,
        costs=costs,
        suites=suites,
    )
    return RunCompareRevisionsOutput(
        found=True,
        kind=input.kind,
        key=input.key,
        since=iso_ms(since),
        until=iso_ms(until),
        baseline=_side(answer.baseline),
        compared=_side(answer.compared),
        truncated=cut,
        served_both=answer.served_both,
        outside_task_set=answer.outside_task_set,
        differs=list(answer.differs),
        cost_not_included=list(COST_NOT_INCLUDED),
        shared_preparation=SHARED_PREPARATION,
        suites=None if suites is None else [_suite(entry) for entry in suites.listed],
        suites_note=SUITES_NOTE if suites is not None else "",
        suites_truncated=suites is not None and suites.truncated,
        statement=answer.statement,
    )
