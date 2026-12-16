"""Two revisions of one item compared by the runs each was served: which entry of the
read record each named version belongs to, and the whole answer from the rows read.

A side holds the runs that were served its revision and not the other, have exactly one
row in the namespaces read and are inside the task set. The statement that reads the run
rows counts them; `comparison` adds what a count needs to be read (the pass share with
its Wilson interval, a null where nothing was graded or timed) and says every count in
sentences. It states an association and names no better side.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from server.memory.domain.read_receipts import MEMORY, ComparedRuns, RunsCost
from server.tasks.domain.revision_outcomes import (
    Entry,
    ambiguous_sentence,
    counted,
    elsewhere_sentence,
    session_runs_sentence,
)
from server.tracker.domain.test_signal import wilson_interval

# The run-row fields a task set filters on and a side lists the values of, in the order
# an answer names them.
TASK_SET_FIELDS = ("agent", "environment", "model", "consumer")
# The values one task-set field takes.
# not a setting: the shape of one request
TASK_SET_VALUES = 20
# The values of one run field a side lists.
# not a setting: the shape of one answer
VALUES_LISTED = 10
BASELINE = "baseline"
COMPARED = "compared"
NOTE = (
    "The counts describe the runs listed. A difference between the two sides is an"
    " association, not a cause: the runs differ in more than the revision they were"
    " served."
)
ONE_REVISION = (
    "baseline and compared name two versions of one content; a comparison needs two revisions"
)
# What a refused read of the sides' cost says narrows it: it reads the turns of the
# sessions of the sides' runs, which the task set chooses.
COST_NARROW = "a shorter window or a narrower task set"
# The work a side's cost leaves out: the figure is what the agents' turns cost.
COST_NOT_INCLUDED = ("capture", "extraction", "curation", "embedding", "indexing", "serving")
# Work done once for both revisions is charged to neither.
SHARED_PREPARATION = "not attributed"
# The suite revisions one answer lists.
# not a setting: the shape of one answer
SUITES_LISTED = 50
SUITES_NOTE = (
    "Result sets are matched by the content hash the read record stored, so a set"
    " recorded under another hash of the same value is not shown."
)


class NamedRevision(NamedTuple):
    """A revision a version names: its versions, ascending, and the (version, content
    hash) pairs of the record that belong to it."""

    versions: tuple[int, ...]
    pairs: tuple[tuple[int, str], ...]


class Named(NamedTuple):
    """The revisions two versions name. A side is None when no revision of the record
    holds its version; `refusal` says why the two cannot be compared at all."""

    baseline: NamedRevision | None = None
    compared: NamedRevision | None = None
    refusal: str = ""


def named_revisions(entries: Sequence[Entry], baseline: int, compared: int) -> Named:
    """The revision that holds each version among its `versions`, from the entries of
    the record (`entries_of`). A version two revisions hold names neither, and two
    versions of one revision are one side: both are refused. The unrecorded entry and a
    revision held by its hash alone hold no version, so no version names them."""
    found: list[Entry | None] = []
    for version in (baseline, compared):
        holders = [e for e in entries if e.revision and version in e.revision.versions]
        if len(holders) > 1:
            return Named(
                refusal=f"version {version} is held by more than one revision in this"
                " window; name another version of the revision"
            )
        found.append(holders[0] if holders else None)
    if found[0] is not None and found[0] is found[1]:
        return Named(refusal=ONE_REVISION)
    sides = [
        NamedRevision(entry.revision.versions, entry.pairs)
        if entry is not None and entry.revision is not None
        else None
        for entry in found
    ]
    return Named(sides[0], sides[1])


def stored_hash(revision: NamedRevision) -> str:
    """The content hash the record stored for the revision, empty when it stored none:
    every pair of a revision holds its one hash or no hash."""
    return next((sha256 for _, sha256 in revision.pairs if sha256), "")


class Cost(NamedTuple):
    """What a side's runs cost in agent execution. `runs_with_cost` and
    `runs_cost_unknown` sum to the side's runs; `turns` and `agent_execution_usd` cover
    the runs with a known cost, and the amount is None, never 0, when none has one."""

    agent_execution_usd: float | None
    turns: int
    runs_with_cost: int
    runs_cost_unknown: int


class SuiteCounts(NamedTuple):
    """The result sets one suite revision holds for one content: how many, and the
    newest set's cases by outcome."""

    sets: int
    passed: int
    failed: int
    unavailable: int


class SuiteSets(NamedTuple):
    """One suite revision with the result sets it holds for each side's content, None
    for a side it holds none for."""

    suite: str
    revision: int
    baseline: SuiteCounts | None
    compared: SuiteCounts | None


class Suites(NamedTuple):
    """The suite revisions that hold a result set for either compared content: the
    first `SUITES_LISTED` by suite name, then newest revision first, whether more
    exist, and the distinct suites among all of them."""

    listed: tuple[SuiteSets, ...]
    truncated: bool
    suites: int


def suite_sets(rows: Iterable[Mapping[str, Any]], hashes: tuple[str, str]) -> Suites:
    """The answer's `suites` from the result-set groups of the item's key (`rows`, as
    `newest_counts` returns them) and the stored content hashes of the baseline and the
    compared revision, in that order. A side whose hash is empty takes no group."""
    found: dict[tuple[str, int], list[SuiteCounts | None]] = {}
    for row in rows:
        for place, sha256 in enumerate(hashes):
            if sha256 and row["content_sha256"] == sha256:
                # Newest revision first inside a suite: the key sorts ascending.
                group = (str(row["suite"]), -int(row["suite_revision"]))
                sides = found.setdefault(group, [None, None])
                sides[place] = SuiteCounts(
                    int(row["sets"]),
                    int(row["passed"]),
                    int(row["failed"]),
                    int(row["unavailable"]),
                )
    entries = [
        SuiteSets(suite, -revision, sides[0], sides[1])
        for (suite, revision), sides in sorted(found.items())
    ]
    return Suites(
        tuple(entries[:SUITES_LISTED]),
        len(entries) > SUITES_LISTED,
        len({entry.suite for entry in entries}),
    )


class Side(NamedTuple):
    """One side of a comparison, as the answer prints it. The grades sum to `runs`, and
    for a memory so do the three reliance counts, which are None for a document and a
    skill. `pass_share` and its interval are None when no run is graded, and the two
    durations when no run holds one. `runs_examined` is the labels served this revision
    and not the other: `runs`, the side's part of the runs the task set left out,
    `runs_elsewhere` and `runs_ambiguous` sum to it."""

    versions: tuple[int, ...]
    runs: int
    grades: dict[str, int]
    pass_share: float | None
    pass_share_interval: tuple[float, float] | None
    reported: int | None
    retrieved_only: int | None
    reliance_unknown: int | None
    duration_ms_p50: int | None
    duration_ms_p90: int | None
    runs_without_duration: int
    top: dict[str, tuple[tuple[str, int], ...]]
    other: dict[str, int]
    runs_examined: int
    runs_elsewhere: int
    runs_ambiguous: int
    session_runs: int
    cost: Cost


class Comparison(NamedTuple):
    """The answer for two revisions the record holds. `suites` is None where the
    answer says nothing of result sets."""

    baseline: Side
    compared: Side
    served_both: int
    outside_task_set: int
    differs: tuple[str, ...]
    statement: str
    suites: Suites | None = None


# A set no label was served: the read returns no row for it.
_NO_RUNS = ComparedRuns(
    *(0,) * 16,
    top={field: () for field in TASK_SET_FIELDS},
    other=dict.fromkeys(TASK_SET_FIELDS, 0),
    differing=(),
)


def _cost(row: ComparedRuns, known: RunsCost | None) -> Cost:
    """A side's cost from the comparison read's row for it and the cost read's: unknown
    when no run of the side has a known cost, or when the two reads did not hold the
    same runs on the side."""
    # The two reads are two statements, and a run can enter or leave a side between
    # them: the cost read's figures are the side's only when both held the same runs,
    # which equal digests say. The bound on the count keeps `runs_with_cost` and
    # `runs_cost_unknown` from going negative for any pair of rows.
    if known is None or known.side_digest != row.runs_digest or not 0 < known.runs <= row.runs:
        return Cost(None, 0, 0, row.runs)
    return Cost(round(known.cost, 6), known.turns, known.runs, row.runs - known.runs)


def _side(
    kind: str,
    versions: tuple[int, ...],
    row: ComparedRuns,
    session_runs: int,
    known: RunsCost | None,
) -> Side:
    graded = row.passed + row.failed
    timed = row.runs > row.untimed
    memory = kind == MEMORY
    return Side(
        versions=versions,
        runs=row.runs,
        grades={"pass": row.passed, "fail": row.failed, "ungraded": row.ungraded},
        # Ungraded runs take no share: the denominator is the graded runs alone.
        pass_share=round(row.passed / graded, 4) if graded else None,
        pass_share_interval=wilson_interval(row.passed, graded),
        reported=row.reported if memory else None,
        retrieved_only=row.retrieved_only if memory else None,
        reliance_unknown=row.reliance_unknown if memory else None,
        duration_ms_p50=row.duration_p50 if timed else None,
        duration_ms_p90=row.duration_p90 if timed else None,
        runs_without_duration=row.untimed,
        top=row.top,
        other=row.other,
        runs_examined=row.labels,
        runs_elsewhere=row.elsewhere,
        runs_ambiguous=row.ambiguous,
        session_runs=session_runs,
        cost=_cost(row, known),
    )


def _side_sentence(name: str, side: Side) -> str:
    """A side's runs, grades and pass share, after its name and its versions."""
    label = "version" if len(side.versions) == 1 else "versions"
    head = f"{name}, {label} {', '.join(str(v) for v in side.versions)}:"
    if not side.runs:
        return f"{head} no readable run in the task set."
    graded = side.grades["pass"] + side.grades["fail"]
    if side.pass_share_interval is None:
        return f"{head} {counted(side.runs, 'run')}, none graded, so no pass share."
    low, high = side.pass_share_interval
    return (
        f"{head} {counted(side.runs, 'run')}; {side.grades['pass']} passed,"
        f" {side.grades['fail']} failed, {side.grades['ungraded']} ungraded; pass share"
        f" {side.pass_share} of {counted(graded, 'graded run')}, 95% interval {low} to"
        f" {high}."
    )


def _unknown_sentences(name: str, side: Side) -> list[str]:
    """What the side could not count toward a grade, in the sentences `run.revision_runs`
    says of a revision, each after the side's name."""
    parts = []
    if side.runs_elsewhere:
        parts.append(elsewhere_sentence(side.runs_elsewhere))
    if side.runs_ambiguous:
        parts.append(ambiguous_sentence(side.runs_ambiguous))
    if side.session_runs:
        parts.append(session_runs_sentence(side.session_runs))
    return [f"{name}: {part}" for part in parts]


def _listed(names: Sequence[str]) -> str:
    """The names as a phrase: one alone, two joined by "and", more with commas before it."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _cost_sentences(sides: Sequence[tuple[str, Side]]) -> list[str]:
    """What each side's runs cost, or that it is unknown, then what the figure leaves
    out. A side with no run says nothing, and with no run on either side neither does
    the answer."""
    parts = []
    for name, side in sides:
        cost = side.cost
        if not side.runs:
            continue
        if cost.agent_execution_usd is None:
            parts.append(
                f"{name}: the agent execution cost of its {counted(side.runs, 'run')} is unknown."
            )
            continue
        # Six places at most, with no exponent and no trailing zero.
        amount = f"{cost.agent_execution_usd:.6f}".rstrip("0").rstrip(".")
        unknown = (
            f"; the cost of {counted(cost.runs_cost_unknown, 'run')} is unknown"
            if cost.runs_cost_unknown
            else ""
        )
        parts.append(
            f"{name}: agent execution cost {amount} USD over {counted(cost.turns, 'turn')}"
            f" of {counted(cost.runs_with_cost, 'run')}{unknown}."
        )
    if parts:
        parts.append(
            f"Cost is agent execution only: {_listed(COST_NOT_INCLUDED)} are not included,"
            " and no shared preparation work is attributed to a revision."
        )
    return parts


def _suites_sentence(suites: Suites) -> str:
    if not suites.suites:
        return "No regression suite holds a result set for either content's stored hash."
    holds = "suite holds" if suites.suites == 1 else "suites hold"
    return f"{suites.suites} regression {holds} result sets for at least one of the two contents."


def comparison(
    kind: str,
    versions: tuple[tuple[int, ...], tuple[int, ...]],
    rows: Iterable[ComparedRuns],
    session_runs: tuple[int, int],
    cut: bool = False,
    *,
    costs: Iterable[RunsCost] = (),
    suites: Suites | None = None,
) -> Comparison:
    """The whole answer for the baseline and the compared revision, whose `versions`
    and `session_runs` are given in that order, from `rows`, the read's counts of the
    labels served the baseline alone (set 1), the compared revision alone (set 2) and
    both (set 3). A set with no label has no row. `cut` says the item's oldest served
    pairs were left out of the read. `costs` holds the cost read's row for each side
    that has a run of known cost: a side takes its row's figures when the row's digest
    is the digest of the side's runs in `rows`, and an unknown cost otherwise. `suites`
    holds the result sets of the two contents where the answer shows them."""
    by_set = {row.served: row for row in rows}
    alone = [by_set.get(1, _NO_RUNS), by_set.get(2, _NO_RUNS)]
    known = {row.served: row for row in costs}
    baseline, compared = (
        _side(kind, versions[n], alone[n], session_runs[n], known.get(n + 1)) for n in range(2)
    )
    # A run served both revisions is evidence for neither, whatever its row says.
    served_both = by_set[3].labels if 3 in by_set else 0
    outside = alone[0].outside + alone[1].outside
    # With an empty side every field would differ, and nothing is compared.
    differs = alone[0].differing if baseline.runs and compared.runs else ()
    parts = [_side_sentence("Baseline", baseline), _side_sentence("Compared", compared)]
    if served_both == 1:
        parts.append("1 run was served both revisions and is in neither side.")
    elif served_both:
        parts.append(f"{served_both} runs were served both revisions and are in neither side.")
    if outside == 1:
        parts.append("1 readable run is outside the task set.")
    elif outside:
        parts.append(f"{outside} readable runs are outside the task set.")
    parts += _unknown_sentences("Baseline", baseline) + _unknown_sentences("Compared", compared)
    if differs:
        parts.append(f"The two sides differ in {_listed(differs)}.")
    parts += _cost_sentences((("Baseline", baseline), ("Compared", compared)))
    if suites is not None:
        parts.append(_suites_sentence(suites))
    if cut:
        parts.append(
            "The oldest served versions in this window were cut from the read; a run"
            " served only those is in no side."
        )
    return Comparison(baseline, compared, served_both, outside, differs, " ".join(parts), suites)


def missing_statement(versions: Sequence[int], cut: bool) -> str:
    """The sentences of an answer that found no revision for `versions`, the versions
    named that the record does not hold; `cut` says the item's oldest served pairs were
    left out of the read. An item that was never served and one that does not exist
    read alike."""
    parts = [
        f"The read record holds no read of version {version} of this item in this window."
        for version in versions
    ]
    if cut:
        parts.append(
            "The oldest served versions in this window were cut from the read; a shorter"
            " window may hold the version."
        )
    return " ".join(parts)
