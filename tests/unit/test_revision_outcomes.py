"""The revisions of one item that reads were served: which entry each pair of the read
record belongs to, the window a read covers, and the sentences that say the counts.

The entries, the window and the sentences are pure functions of
`server/tasks/domain/revision_outcomes.py`. Two rules live in SQL and are run there: the
form of an MCP session's run, and the tally of an entry's runs against the run rows of
the namespaces read (`run_tally` of `server/memory/store/receipt_reads.py`).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from server.core import ch_params
from server.memory.domain.read_receipts import DOCUMENT, MEMORY, SKILL, RunTally, ServedPair
from server.memory.store import receipt_reads
from server.tasks.domain import revision_outcomes as ro
from server.tasks.domain.reliance import Revision
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL, is_session_run_id
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

V1 = 1_780_000_000_000_000_001
V2 = 1_780_000_000_000_000_002
V3 = 1_780_000_000_000_000_003
H1 = "a" * 64
H2 = "b" * 64
T0 = datetime(2026, 3, 1, 12, 0, 0)
NOW = datetime(2026, 6, 1, 9, 30, 15, 250000)
# The receipt retention by default (`retention_read_receipts_days`).
DAYS = 190


def _pair(version: int, sha256: str, at: int = 0, receipts: int = 1) -> ServedPair:
    return ServedPair(version, sha256, receipts, T0 + timedelta(seconds=at))


# ------------------------------------------------------------------ entries


def test_versions_of_one_content_are_one_revision() -> None:
    """A row and its search document are written at different versions: one content is
    one revision under both. Grouped by version, the answer would list it twice."""
    entries = ro.entries_of([_pair(V1, H1, at=1), _pair(V2, H1, at=5), _pair(V3, H2, at=3)])

    assert [(e.revision, e.pairs, e.last_served) for e in entries] == [
        (Revision(H1, (V1, V2)), ((V1, H1), (V2, H1)), T0 + timedelta(seconds=5)),
        (Revision(H2, (V3,)), ((V3, H2),), T0 + timedelta(seconds=3)),
    ]


def test_reads_whose_revision_was_not_recorded_are_one_entry() -> None:
    """A passage hit and an item whose notes disagreed store neither a version nor a
    hash. They are one entry that is no revision, after a recorded one served in the
    same second."""
    entries = ro.entries_of([_pair(0, "", at=4, receipts=7), _pair(V1, H1, at=4)])

    assert [(e.revision, e.pairs) for e in entries] == [
        (Revision(H1, (V1,)), ((V1, H1),)),
        (None, ((0, ""),)),
    ]
    # Alone, they are still one entry, and not a recorded one.
    [alone] = ro.entries_of([_pair(0, "", at=4)])
    assert alone.revision is None


def test_a_hashless_read_at_a_version_two_revisions_hold_joins_neither() -> None:
    """A key several users' rows hold can store two contents at one version. A read of
    that version with no hash is not a read of either content: it is unrecorded."""
    entries = ro.entries_of(
        [_pair(V1, H1, at=1), _pair(V1, H2, at=2), _pair(V1, "", at=3), _pair(0, "", at=0)]
    )

    assert [(e.revision, e.pairs) for e in entries] == [
        (None, ((V1, ""), (0, ""))),
        (Revision(H2, (V1,)), ((V1, H2),)),
        (Revision(H1, (V1,)), ((V1, H1),)),
    ]


def test_a_hashless_read_joins_the_one_revision_that_lists_its_version() -> None:
    entries = ro.entries_of([_pair(V1, H1, at=1), _pair(V1, "", at=2), _pair(V2, "", at=0)])

    assert [(e.revision, e.pairs) for e in entries] == [
        (Revision(H1, (V1,)), ((V1, H1), (V1, ""))),
        # A version no hashed revision lists is a revision of its own.
        (Revision("", (V2,)), ((V2, ""),)),
    ]


def test_a_revision_held_by_hash_alone_has_no_versions_and_is_not_comparable() -> None:
    from server.tasks.api.models_revision import RunRevisionRunsInput
    from server.tasks.app.revision_runs import _revision

    [entry] = ro.entries_of([_pair(0, H1, at=1)])
    assert entry.revision == Revision(H1, ())

    asked = RunRevisionRunsInput(org="o", namespace="n", key="metric/active-users")
    listed = _revision(asked, entry, _counts(), None, {}, None)

    assert (listed.versions, listed.comparable, listed.revision_recorded) == ([], False, True)
    assert listed.written_at is None
    assert listed.statement.startswith("Held by its content alone: ")
    # The answer carries no hash.
    assert H1 not in listed.model_dump_json()


def test_entries_are_ordered_by_last_served_then_version_then_recorded_first() -> None:
    entries = ro.entries_of(
        [
            _pair(V1, H1, at=9),
            _pair(V3, H2, at=9),
            _pair(0, "", at=9),
            _pair(V2, "", at=10),
        ]
    )

    assert [e.revision for e in entries] == [
        Revision("", (V2,)),
        Revision(H2, (V3,)),
        Revision(H1, (V1,)),
        None,
    ]


def test_every_pair_is_in_exactly_one_entry() -> None:
    pairs = [
        _pair(V1, H1),
        _pair(V1, H2),
        _pair(V1, ""),
        _pair(V2, H1),
        _pair(V3, ""),
        _pair(0, H2),
        _pair(0, ""),
    ]

    placed = [pair for entry in ro.entries_of(pairs) for pair in entry.pairs]

    assert sorted(placed) == sorted((p.version, p.sha256) for p in pairs)


# ------------------------------------------------------------------ written_at


def test_written_at_is_the_lowest_versions_write_time_and_null_for_a_revision_number() -> None:
    from server.memory.app import curation
    from server.memory.store.rows import version_time

    revision = Revision(H1, (V1, V2))
    assert ro.written_at(MEMORY, revision) == version_time(V1)
    # The bounds are the curation's: a version outside them is no write time there either.
    for version, a_time in (
        (ro.WRITE_TIME_MIN_NS - 1, False),
        (ro.WRITE_TIME_MIN_NS, True),
        (ro.WRITE_TIME_END_NS - 1, True),
        (ro.WRITE_TIME_END_NS, False),
    ):
        assert (ro.written_at(MEMORY, Revision("", (version,))) is not None) is a_time, version
        assert (curation._version_time(version) is not None) is a_time, version
        if a_time:
            assert ro.written_at(MEMORY, Revision("", (version,))) == version_time(version)
    # A document's and a skill's version is a revision number, whatever its size.
    assert ro.written_at(DOCUMENT, Revision("", (3,))) is None
    assert ro.written_at(SKILL, Revision(H1, (V1,))) is None
    assert ro.written_at(MEMORY, Revision(H1, ())) is None
    assert ro.written_at(MEMORY, None) is None


# ------------------------------------------------------------------ the sentences


def _counts(**changed: int) -> object:
    from server.memory.domain.read_receipts import RevisionCounts

    counts = {"receipts": 3, "unlabelled": 0, "runs": 0, "session_runs": 0, "readers": 2}
    counts.update(changed)
    return RevisionCounts(1, **counts, first_served=T0, last_served=T0 + timedelta(hours=1))


def test_the_statement_says_each_count_and_each_unknown() -> None:
    first, last = "2026-03-01T12:00:00.000Z", "2026-03-01T13:00:00.000Z"

    def said(name: str, kind: str, tally: RunTally | None, **counts: int) -> str:
        return ro.revision_statement(
            name,
            first_served_at=first,
            last_served_at=last,
            runs=ro.run_outcomes(kind, tally),
            **counts,
        )

    # 12 runs: 7 readable (3 pass, 2 fail, 2 not graded; 3 reported, 2 not, 2 stored in
    # another namespace), 3 elsewhere and 2 ambiguous.
    plural = said(
        ro.revision_name(MEMORY, Revision(H1, (V1,)), "2026-05-28T20:26:40.000Z"),
        MEMORY,
        RunTally(1, 12, 7, 3, 2, 3, 2, 2, 3, 2, 2, ()),
        receipts=15,
        readers=2,
        session_runs=2,
        unlabelled_receipts=4,
    )
    assert plural == (
        "Written 2026-05-28T20:26:40.000Z. The record holds 15 reads of it by 2 readers, from"
        f" {first} to {last}. 12 runs read it. 2 MCP sessions read it under the session's own"
        " run, which holds no grade. 4 reads named no run."
        " 7 runs can be read here: 3 graded pass, 2 graded fail, 2 not graded."
        " Of the runs stored in its namespace, 3 reported relying on it and 2 did not."
        " 2 runs stored in another namespace cannot report it: a report names keys of the"
        " run's own namespace."
        " 3 runs are not shown: their rows are in a namespace this call did not read, were"
        " erased, or were never opened."
        " 2 run labels matched a run in more than one namespace read and took no grade."
        " 2 or more runs that read this revision were graded fail."
    )
    one_of_each = RunTally(1, 4, 2, 1, 1, 1, 0, 1, 1, 0, 1, ())
    singular = said(
        ro.revision_name(MEMORY, Revision("", (7,)), None),
        MEMORY,
        one_of_each,
        receipts=4,
        readers=1,
        session_runs=1,
        unlabelled_receipts=1,
    )
    assert singular == (
        f"Version 7. The record holds 4 reads of it by 1 reader, from {first} to {last}."
        " 4 runs read it. 1 MCP session read it under the session's own run, which holds no"
        " grade. 1 read named no run."
        " 2 runs can be read here: 1 graded pass, 0 graded fail, 1 not graded."
        " Of the runs stored in its namespace, 1 reported relying on it and 0 did not."
        " 1 run stored in another namespace cannot report it: a report names keys of the"
        " run's own namespace."
        " 1 run is not shown: its row is in a namespace this call did not read, was erased,"
        " or was never opened."
        " 1 run label matched a run in more than one namespace read and took no grade."
    )
    # A document has no reliance sentence, whatever the run rows hold.
    document = said(
        ro.revision_name(DOCUMENT, Revision("", (3, 4)), None),
        DOCUMENT,
        RunTally(1, 1, 1, 0, 0, 0, 1, 0, 1, 0, 0, ()),
        receipts=1,
        readers=1,
        session_runs=0,
        unlabelled_receipts=0,
    )
    assert document == (
        f"Revision 3. The record holds 1 read of it by 1 reader, from {first} to {last}."
        " 1 run read it. 1 run can be read here: 0 graded pass, 1 graded fail, 0 not graded."
    )
    # A zero count has no sentence.
    quiet = said(
        ro.revision_name(MEMORY, None, None),
        MEMORY,
        None,
        receipts=2,
        readers=1,
        session_runs=0,
        unlabelled_receipts=0,
    )
    assert quiet == (
        "Reads whose revision was not recorded. The record holds 2 reads of it by 1 reader,"
        f" from {first} to {last}."
    )
    # A memory whose lowest version is no write time is named by that version.
    assert ro.revision_name(MEMORY, Revision("", (7,)), None) == "Version 7."
    assert ro.revision_name(SKILL, Revision(H1, (2,)), None) == "Revision 2."
    assert ro.revision_name(MEMORY, Revision(H1, ()), None) == (
        "Held by its content alone: the record has no version for it, so it cannot be named"
        " in a comparison."
    )


def test_the_answers_statement_says_what_was_found_cut_and_listed() -> None:
    since, until = "2026-05-02T09:30:15.000Z", "2026-06-01T09:30:16.000Z"

    def said(**facts: object) -> str:
        facts = {"recorded": 0, "unrecorded": False, "cut": False, "more_than": None, **facts}
        return ro.answer_statement("memory", since, until, **facts)  # type: ignore[arg-type]

    assert said() == (
        f"No served read of this memory is on record from {since} to {until}. An item that"
        " was never served and one that does not exist answer alike."
    )
    assert said(recorded=1) == (
        f"The record holds reads of 1 revision of this memory from {since} to {until}."
    )
    assert said(recorded=3, unrecorded=True, more_than=2) == (
        f"The record holds reads of 3 revisions of this memory from {since} to {until}."
        " Some reads recorded no revision; they are one entry."
        " The 2 served most recently are listed."
    )
    assert said(unrecorded=True) == (
        f"The record holds reads of this memory from {since} to {until}."
        " Some reads recorded no revision; they are one entry."
    )
    assert said(recorded=40, cut=True, more_than=10) == (
        f"The record holds reads of more revisions of this memory from {since} to {until}"
        " than one read takes: the oldest are left out and the total is not known."
        " The 10 served most recently are listed."
    )


# ------------------------------------------------------------------ the session form

_LABELS = [
    "mcp-" + "0" * 40,
    "mcp-" + "9af3" * 10,
    "mcp-" + "0" * 39,
    "mcp-" + "0" * 41,
    "MCP-" + "0" * 40,
    "mcp-" + "A" * 40,
    "mcp-" + "g" * 40,
    "x-mcp-" + "0" * 40,
    "mcp-" + "0" * 40 + "\n",
    "run-1",
    "-",
    "",
]


@needs_clickhouse
def test_the_session_form_in_sql_matches_the_python_check() -> None:
    """The counts tell a session's own run from a run by `match`: a label the two forms
    disagree on would count under `runs` in one read and under `session_runs` in
    another."""
    rows = run(
        [],
        "SELECT label, match(label, {form:String}) AS session"
        " FROM (SELECT arrayJoin({labels:Array(String)}) AS label)",
        {"form": SESSION_RUN_ID_SQL, "labels": _LABELS},
    )

    assert len(rows) == len(_LABELS)
    for row in rows:
        assert bool(row["session"]) is is_session_run_id(row["label"]), row["label"]
    assert sum(1 for row in rows if row["session"]) == 2


# ------------------------------------------------------------------ the bounds


def test_the_pair_cap_fits_one_parameter() -> None:
    """The second read binds the listed entries' pairs as one parameter."""
    longest = [(2**64 - 1, "f" * 64)] * ro.PAIR_CAP

    assert ch_params.fits(longest)
    assert not ch_params.fits(longest * 2)


def test_the_window_defaults_rounds_and_refuses() -> None:
    days = timedelta(days=1)
    # No bound: 30 days up to now, `until` ending after now's second.
    assert ro.window_of(None, None, NOW, DAYS) == (
        datetime(2026, 5, 2, 9, 30, 15),
        datetime(2026, 6, 1, 9, 30, 16),
    )
    # An `until` later than now is now; an aware bound is read in UTC.
    later = (NOW + days).replace(tzinfo=UTC)
    since = datetime(2026, 5, 30, 11, 0, 0, 900000, tzinfo=timezone(timedelta(hours=2)))
    assert ro.window_of(since, later, NOW, DAYS) == (
        datetime(2026, 5, 30, 9, 0, 0),
        datetime(2026, 6, 1, 9, 30, 16),
    )
    # `until` on a whole second is exclusive as given.
    whole = datetime(2026, 5, 31, 0, 0, 0)
    assert ro.window_of(whole - days, whole, NOW, DAYS) == (whole - days, whole)

    backwards = "since must be before until and before now"
    assert ro.window_of(whole, whole, NOW, DAYS) == backwards
    assert ro.window_of(whole, whole - days, NOW, DAYS) == backwards
    assert ro.window_of(NOW + days, None, NOW, DAYS) == backwards
    too_long = "the window spans at most 190 days, as long as a read receipt is kept; shorten it"
    assert ro.window_of(NOW - 191 * days, None, NOW, DAYS) == too_long
    assert isinstance(ro.window_of(NOW - 190 * days, None, NOW, DAYS), tuple)
    # An offset that takes a bound out of the calendar is refused, not raised.
    edge = datetime(9999, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert isinstance(ro.window_of(None, edge, NOW, DAYS), str)
    start = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=5)))
    assert isinstance(ro.window_of(start, None, NOW, DAYS), str)
    # A window that starts before 1970 is refused: a receipt's time cannot hold the bound,
    # and the statement would fail on it.
    out_of_range = "since and until must be dates between 1970 and 9999"
    assert ro.window_of(datetime(1, 1, 1), datetime(1, 2, 1), NOW, DAYS) == out_of_range
    before = datetime(1969, 12, 31, 23, 59, 59)
    assert ro.window_of(before, datetime(1970, 1, 2), NOW, DAYS) == out_of_range
    assert isinstance(ro.window_of(datetime(1970, 1, 1), datetime(1970, 1, 2), NOW, DAYS), tuple)
    # So is an `until` whose default start falls before 1970, or out of the calendar.
    assert ro.window_of(None, datetime(1970, 1, 10), NOW, DAYS) == out_of_range
    assert ro.window_of(None, datetime(1, 1, 5), NOW, DAYS) == out_of_range


class _PastTheWindow(Exception):
    """The handler accepted its window and went on to its first read."""


def _first_read() -> None:
    raise _PastTheWindow


@pytest.mark.parametrize("name", ["revision_compare", "revision_runs"])
def test_the_longest_window_is_the_records_retention(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Both revision reads bound their window by the receipt retention as set at call
    time: a window past it would read receipts retention has dropped."""
    import importlib

    from server.core.datetimes import naive_utc_now
    from server.core.errors import ValidationError
    from server.settings import settings
    from server.settings.catalog import StorageSettings
    from server.tasks.api.models_revision import RunCompareRevisionsInput, RunRevisionRunsInput

    field = StorageSettings.model_fields["retention_read_receipts_days"]
    shortest = next(m.ge for m in field.metadata if hasattr(m, "ge"))
    assert field.default == DAYS and ro.DEFAULT_WINDOW_DAYS <= shortest

    async def namespaces(org: str, namespace: str, named: list[str]) -> list[str]:
        return [namespace]

    h = importlib.import_module(f"server.tasks.app.{name}")
    monkeypatch.setattr(h, "readable_namespaces", namespaces)
    monkeypatch.setattr(h, "get_client", _first_read)
    monkeypatch.setattr(settings, "retention_read_receipts_days", 365)

    def asked(days: int) -> None:
        since = naive_utc_now() - timedelta(days=days)
        if name == "revision_compare":
            handled = h.handle_run_compare_revisions(
                RunCompareRevisionsInput(
                    org="o", namespace=TEAM, key=KEY, baseline="1", compared="2", since=since
                )
            )
        else:
            handled = h.handle_run_revision_runs(
                RunRevisionRunsInput(org="o", namespace=TEAM, key=KEY, since=since)
            )
        asyncio.run(handled)

    with pytest.raises(_PastTheWindow):
        asked(300)  # past the default retention, inside the one set
    longer = "the window spans at most 365 days, as long as a read receipt is kept; shorten it"
    with pytest.raises(ValidationError, match=longer):
        asked(366)


# ------------------------------------------------------------------ the runs of an entry

KEY = "metric/active-users"
TEAM = "team-metrics"
HOME = "alice-home"


def _run(
    run_id: str,
    namespace: str = TEAM,
    grade: str = "",
    used: tuple[str, ...] = (),
    version: int = 1,
) -> str:
    """One version of a run's row."""
    report = "[" + ", ".join(f"'{key}'" for key in used) + "]"
    return (
        "INSERT INTO loom.agent_runs"
        " (org, namespace, agent, run_id, goal, status, grade, memories_used, version)"
        f" VALUES ('o', '{namespace}', 'a', '{run_id}', 'g', 'completed', '{grade}', {report},"
        f" {version})"
    )


def _tally(
    served: list[tuple[str, int, int]],
    runs: list[str],
    *,
    read: tuple[str, ...] = (TEAM,),
    kind: str = MEMORY,
    listed: int = ro.RUNS_LISTED,
) -> dict[int, RunTally]:
    """The tally the statement returns for each revision by its number. `served` holds
    one (run label, revision number, seconds ago) for each receipt of `KEY` in `TEAM`;
    `runs` are the run rows stored; `read` are the namespaces whose run rows are read."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    values = ", ".join(
        f"('{now - timedelta(seconds=ago)}', 'o', '{TEAM}', '{kind}', '{KEY}', {rev}, '{label}')"
        for label, rev, ago in served
    )
    receipts = (
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, version, run_id)"
        f" VALUES {values}"
    )
    ch = LocalCH(ddl("read_receipts"), ddl("agent_runs"), receipts, *runs)
    rows = asyncio.run(
        receipt_reads.run_tally(
            ch,
            "o",
            TEAM,
            kind,
            KEY,
            since=now - timedelta(hours=1),
            until=now + timedelta(seconds=1),
            groups=[[(1, "")], [(2, "")]],
            run_namespaces=list(read),
            listed=listed,
        )
    )
    return {row.rev: row for row in rows}


def _sums_hold(kind: str, tally: RunTally) -> None:
    runs = ro.run_outcomes(kind, tally)
    assert runs.readable + runs.elsewhere + runs.ambiguous == runs.runs
    assert set(runs.grades) == {"pass", "fail", "ungraded"}
    assert sum(runs.grades.values()) == runs.readable
    reliance = (runs.reported, runs.retrieved_only, runs.reliance_unknown)
    if kind == MEMORY:
        assert sum(n for n in reliance if n is not None) == runs.readable
    else:
        assert reliance == (None, None, None)


@needs_clickhouse
def test_a_run_counts_once_however_many_receipts() -> None:
    """Three reads under one run, whose row was written twice (graded after it closed).
    Fails when a receipt or an earlier version of the row counts as a run of its own."""
    tally = _tally(
        [("run-a", 1, 30), ("run-a", 1, 20), ("run-a", 1, 10)],
        [_run("run-a"), _run("run-a", grade="pass", version=2)],
    )

    assert set(tally) == {1}
    assert (tally[1].runs, tally[1].readable, tally[1].passed, tally[1].ungraded) == (1, 1, 1, 0)
    assert tally[1].listed == ("run-a",)


@needs_clickhouse
def test_a_label_with_no_row_counts_elsewhere_and_takes_no_grade() -> None:
    """One label no run ever opened, and one whose failed run is stored in a namespace
    the call does not read. Fails when either is graded, listed or told from the other."""
    tally = _tally(
        [("run-never-opened", 1, 20), ("run-at-home", 1, 10)],
        [_run("run-at-home", HOME, grade="fail")],
    )[1]

    assert (tally.runs, tally.readable, tally.elsewhere, tally.ambiguous) == (2, 0, 2, 0)
    assert (tally.passed, tally.failed, tally.ungraded) == (0, 0, 0)
    assert (tally.reported, tally.retrieved_only, tally.reliance_unknown) == (0, 0, 0)
    assert tally.listed == ()


@needs_clickhouse
def test_a_label_in_two_namespaces_is_ambiguous() -> None:
    """Rows of two namespaces read hold one label. Fails when either row's grade is
    counted or the label is listed."""
    tally = _tally(
        [("run-twice", 1, 10)],
        [_run("run-twice", TEAM, grade="pass"), _run("run-twice", HOME, grade="fail")],
        read=(TEAM, HOME),
    )[1]

    assert (tally.runs, tally.readable, tally.elsewhere, tally.ambiguous) == (1, 0, 0, 1)
    assert (tally.passed, tally.failed, tally.ungraded) == (0, 0, 0)
    assert tally.listed == ()
    assert ro.run_outcomes(MEMORY, tally).flags == ()


@needs_clickhouse
def test_reported_and_retrieved_only_count_runs_of_the_items_namespace() -> None:
    tally = _tally(
        [("run-reports", 1, 30), ("run-reads", 1, 20), ("run-reports-another", 1, 10)],
        [
            _run("run-reports", used=("metric/churn", KEY)),
            _run("run-reads"),
            _run("run-reports-another", used=("metric/churn",)),
        ],
    )[1]

    assert (tally.readable, tally.reported, tally.retrieved_only, tally.reliance_unknown) == (
        3,
        1,
        2,
        0,
    )


@needs_clickhouse
def test_a_readable_run_stored_elsewhere_is_reliance_unknown() -> None:
    """A run stored in another namespace the call reads names the same key text in its
    report: the key of its own namespace. Fails when it counts as reported."""
    tally = _tally(
        [("run-at-home", 1, 10)],
        [_run("run-at-home", HOME, grade="pass", used=(KEY,))],
        read=(TEAM, HOME),
    )[1]

    assert (tally.readable, tally.passed) == (1, 1)
    assert (tally.reported, tally.retrieved_only, tally.reliance_unknown) == (0, 0, 1)


@needs_clickhouse
def test_the_three_sums_hold() -> None:
    """Runs of every kind over two revisions, one label under both. Fails when a label
    is in two counts of one sum or in none."""
    served = [
        ("run-pass", 1, 90),
        ("run-fail", 1, 80),
        ("run-other-grade", 1, 70),
        ("run-at-home", 1, 60),
        ("run-twice", 1, 50),
        ("run-never-opened", 1, 40),
        ("run-pass", 2, 30),
        ("run-unread", 2, 20),
    ]
    runs = [
        _run("run-pass", grade="pass", used=(KEY,)),
        _run("run-fail", grade="fail"),
        _run("run-other-grade", grade="partial"),
        _run("run-at-home", HOME, grade="fail"),
        _run("run-twice", TEAM),
        _run("run-twice", HOME),
        _run("run-unread", "bob-home", grade="pass"),
    ]

    for kind in (MEMORY, DOCUMENT):
        tally = _tally(served, runs, read=(TEAM, HOME), kind=kind)
        first, second = tally[1], tally[2]
        assert (first.runs, first.readable, first.elsewhere, first.ambiguous) == (6, 4, 1, 1)
        # A stored grade that is neither pass nor fail is not graded.
        assert (first.passed, first.failed, first.ungraded) == (1, 2, 1)
        # A run that was served both revisions counts under each.
        assert (second.runs, second.readable, second.elsewhere, second.passed) == (2, 1, 1, 1)
        for row in (first, second):
            _sums_hold(kind, row)
    assert ro.run_outcomes(MEMORY, first)[5:8] == (1, 2, 1)
    _sums_hold(MEMORY, RunTally(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, ()))


@needs_clickhouse
def test_repeated_failures_needs_two_failed_readable_runs() -> None:
    """Revision 1 has one failed run the call reads and two it does not; revision 2 has
    two it reads. Fails when one failure, or failures of runs stored elsewhere, raise
    the flag."""
    tally = _tally(
        [
            ("run-f1", 1, 50),
            ("run-h1", 1, 40),
            ("run-h2", 1, 30),
            ("run-f1", 2, 20),
            ("run-f2", 2, 10),
        ],
        [
            _run("run-f1", grade="fail"),
            _run("run-f2", grade="fail"),
            _run("run-h1", HOME, grade="fail"),
            _run("run-h2", HOME, grade="fail"),
        ],
    )

    once, twice = ro.run_outcomes(MEMORY, tally[1]), ro.run_outcomes(MEMORY, tally[2])
    assert (once.grades["fail"], once.elsewhere, once.flags) == (1, 2, ())
    assert (twice.grades["fail"], twice.flags) == (2, (ro.REPEATED_FAILURES,))
    assert ro.FLAG_TITLES[ro.REPEATED_FAILURES] == (
        "2 or more runs that read this revision were graded fail"
    )
    assert ro.REPEATED_FAILURES_MIN == 2


@needs_clickhouse
def test_the_listed_runs_are_the_readable_ones_served_most_recently() -> None:
    """Fails when a run that is not readable takes a place, when an older read of a run
    decides its place, or when the list passes its bound."""
    tally = _tally(
        [
            ("run-old", 1, 50),
            ("run-mid", 1, 40),
            ("run-new", 1, 30),
            ("run-at-home", 1, 20),
            ("run-old", 1, 10),
        ],
        [_run("run-old"), _run("run-mid"), _run("run-new"), _run("run-at-home", HOME)],
        listed=2,
    )[1]

    assert (tally.readable, tally.elsewhere) == (3, 1)
    assert tally.listed == ("run-old", "run-new")


def test_a_listed_run_reads_from_its_one_row_or_is_left_out() -> None:
    """The rows read by id for the listed labels. A label whose row was erased since it
    was counted, or that a second namespace now holds, is left out; a run stored outside
    the item's namespace, and any run of a document, has no reported state."""
    graded = datetime(2026, 3, 1, 12, 0, 0)

    def row(run_id: str, namespace: str = TEAM, **changed: Any) -> dict[str, Any]:
        stored = {
            "namespace": namespace,
            "run_id": run_id,
            "status": "completed",
            "grade": "",
            "grade_source": "",
            "graded_at": None,
            "duration_ms": 0,
            "names_key": 0,
        }
        return {**stored, **changed}

    rows = [
        row(
            "run-b", grade="fail", grade_source="ci", graded_at=graded, duration_ms=40, names_key=1
        ),
        row("run-home", HOME, grade="pass", names_key=1),
        row("run-twice"),
        row("run-twice", HOME),
    ]
    labels = ("run-home", "run-erased", "run-twice", "run-b")
    by_label = ro.rows_by_label(rows)

    assert sorted(by_label) == ["run-b", "run-home"]
    listed = ro.listed_runs(MEMORY, TEAM, labels, by_label)

    assert listed == [
        ro.ListedRun(HOME, "run-home", "completed", "pass", "", None, 0, None),
        ro.ListedRun(TEAM, "run-b", "completed", "fail", "ci", graded, 40, True),
    ]
    reported = [run.reported for run in ro.listed_runs(DOCUMENT, TEAM, labels, by_label)]
    assert reported == [None, None]


# ------------------------------------------------------------------ problem reports

A = Revision(H1, (V1,))
B = Revision(H2, (V2,))
H3 = "c" * 64


def _report(
    report_id: str, version: int = 0, sha256: str = "", state: str = "open", resolved_by: int = 0
) -> ro.ReportRef:
    return ro.ReportRef(report_id, state, version, sha256, resolved_by)


def test_a_report_is_tied_by_its_hash_before_its_version() -> None:
    """A report that stored revision A's hash and a version revision B holds names A."""
    counts = ro.report_counts([A, B], [_report("r-1", version=V2, sha256=H1)])

    assert counts.revisions == (
        ro.RevisionReports(1, 0, ("r-1",), (), 0),
        ro.RevisionReports(0, 0, (), (), 0),
    )
    assert counts.other == 0


def test_a_report_with_no_matching_hash_is_tied_by_its_version() -> None:
    """The hash of a served value can differ from the stored one: the version ties it."""
    counts = ro.report_counts([A, B], [_report("r-1", version=V2, sha256=H3)])

    assert [(r.open, r.ids) for r in counts.revisions if r] == [(0, ()), (1, ("r-1",))]
    assert counts.other == 0
    # A revision the record holds by a hashless read of one version is named the same way.
    alone = ro.report_counts([Revision("", (V3,))], [_report("r-2", version=V3)])
    assert alone.revisions == (ro.RevisionReports(1, 0, ("r-2",), (), 0),)


def test_a_report_at_a_version_two_revisions_hold_is_counted_apart() -> None:
    both = [Revision(H1, (V1, V2)), Revision(H2, (V2, V3))]

    counts = ro.report_counts(both, [_report("r-1", version=V2, sha256=H3)])

    assert [(r.open, r.closed, r.ids) for r in counts.revisions if r] == [(0, 0, ())] * 2
    assert counts.other == 1


def test_a_report_with_no_version_and_no_hash_is_counted_apart() -> None:
    reports = [_report("r-none"), _report("r-unlisted", version=V3, sha256=H3)]

    counts = ro.report_counts([A, B], reports)

    assert [(r.open, r.closed) for r in counts.revisions if r] == [(0, 0), (0, 0)]
    assert counts.other == 2


def test_open_closed_and_other_sum_to_the_reports_read() -> None:
    states = ("open", "taken", "needs_evidence", "resolved", "dismissed")
    reports = [
        _report(f"r-{n}", version=(V1, V2, V3, 0)[n % 4], state=states[n % 5]) for n in range(40)
    ]

    counts = ro.report_counts([A, B, None], reports)

    first, second, unrecorded = counts.revisions
    assert first is not None and second is not None
    # No report can name the entry whose revision was not recorded.
    assert unrecorded is None
    assert (first.open, first.closed, second.open, second.closed) == (6, 4, 6, 4)
    assert first.open + first.closed + second.open + second.closed + counts.other == 40
    assert counts.truncated is False
    # One report more than an answer counts is cut, and the counts cover the newest.
    many = [_report(f"r-{n}", version=V1) for n in range(ro.REPORTS_READ + 1)]
    cut = ro.report_counts([A], many)
    [only] = cut.revisions
    assert only is not None and (only.open, cut.other, cut.truncated) == (ro.REPORTS_READ, 0, True)


def test_at_most_twenty_ids_are_listed_newest_first() -> None:
    # The store returns the newest filed first.
    reports = [_report(f"r-{n:02d}", version=V1, resolved_by=V2) for n in range(25)]

    [named, resolver] = ro.report_counts([A, B], reports).revisions

    assert named is not None and resolver is not None
    assert named.open == 25
    assert named.ids == tuple(f"r-{n:02d}" for n in range(ro.REPORT_IDS_LISTED))
    assert resolver.resolved == named.ids and ro.REPORT_IDS_LISTED == 20
    # The count is of every report the revision resolved, not of the ids listed.
    assert resolver.resolved_count == 25


def test_the_resolving_revision_lists_the_report_it_resolved() -> None:
    reports = [
        _report("r-fixed", version=V1, state="resolved", resolved_by=V2),
        # No listed revision holds the version that resolved this one.
        _report("r-elsewhere", version=V1, state="resolved", resolved_by=V3),
        _report("r-open", version=V1),
    ]

    [named, resolver] = ro.report_counts([A, B], reports).revisions

    assert named == ro.RevisionReports(1, 2, ("r-fixed", "r-elsewhere", "r-open"), (), 0)
    assert resolver == ro.RevisionReports(0, 0, (), ("r-fixed",), 1)
    # A version two listed revisions hold marks neither.
    both = [Revision(H1, (V1, V2)), Revision(H2, (V2,))]
    shared = ro.report_counts(both, [_report("r-fixed", sha256=H1, resolved_by=V2)])
    assert [r.resolved for r in shared.revisions if r] == [(), ()]
    assert ro.version_of("") == 0 and ro.version_of(str(V2)) == V2 and ro.version_of("v2") == 0


def _said(reports: ro.RevisionReports | None, kind: str = MEMORY) -> str:
    return ro.revision_statement(
        "Version 7.",
        receipts=3,
        readers=2,
        first_served_at="2026-03-01T12:00:00.000Z",
        last_served_at="2026-03-01T13:00:00.000Z",
        runs=ro.run_outcomes(kind, None),
        session_runs=0,
        unlabelled_receipts=0,
        reports=reports,
    )


def test_report_fields_are_null_and_no_flag_is_set_without_the_reports() -> None:
    """The caller is no administrator, so the reports were not read."""
    counts = ro.report_counts([A, B, None], None)

    assert counts == ro.ReportCounts((None, None, None), None, False)
    runs = ro.run_outcomes(MEMORY, None)
    assert ro.revision_flags(runs, None) == ()
    assert "report" not in _said(None)
    answer = ro.answer_statement(
        MEMORY,
        "2026-03-01T12:00:00.000Z",
        "2026-03-02T12:00:00.000Z",
        recorded=2,
        unrecorded=True,
        cut=False,
        more_than=None,
        reports_other=counts.other,
        reports_truncated=counts.truncated,
    )
    assert "report" not in answer


def test_the_statement_says_the_report_counts() -> None:
    base = _said(None)
    two = ro.RevisionReports(1, 1, ("r-1", "r-2"), (), 0)
    one = ro.RevisionReports(1, 0, ("r-1",), ("r-9",), 1)

    assert _said(two) == base + " 2 problem reports name this revision: 1 open, 1 closed."
    assert _said(one) == (
        base + " 1 problem report names this revision: 1 open, 0 closed."
        " This revision resolved 1 problem report."
    )
    assert _said(ro.RevisionReports(0, 0, (), ("r-8", "r-9"), 2)) == (
        base + " This revision resolved 2 problem reports."
    )
    # Past the ids one revision lists, the statement still counts every report it resolved.
    listed = tuple(f"r-{n:02d}" for n in range(ro.REPORT_IDS_LISTED))
    assert _said(ro.RevisionReports(0, 0, (), listed, 25)) == (
        base + " This revision resolved 25 problem reports."
    )
    # A revision no report names says nothing of reports.
    assert _said(ro.RevisionReports(0, 0, (), (), 0)) == base
    failing = ro.run_outcomes(MEMORY, None)._replace(flags=(ro.REPEATED_FAILURES,))
    assert ro.revision_flags(failing, two) == (ro.REPEATED_FAILURES, ro.PROBLEM_REPORTED)
    assert ro.revision_flags(failing, ro.RevisionReports(0, 0, (), ("r-9",), 1)) == (
        ro.REPEATED_FAILURES,
    )
    assert ro.FLAG_TITLES[ro.PROBLEM_REPORTED] == "A problem report names this revision"

    since, until = "2026-03-01T12:00:00.000Z", "2026-03-02T12:00:00.000Z"

    def answer(**reports: Any) -> str:
        return ro.answer_statement(
            MEMORY, since, until, recorded=2, unrecorded=False, cut=False, more_than=None, **reports
        )

    found = answer()
    assert answer(reports_other=0) == found
    assert answer(reports_other=3) == (
        found + " 3 problem reports on this item name no revision listed here."
    )
    assert answer(reports_other=1, reports_truncated=True) == (
        found + " 1 problem report on this item names no revision listed here."
        " Only the newest 500 problem reports on this item were read."
    )
    listed = ro.OpenedReport("r-1", "resolved", "7", "9", listed=True, version_held=True)
    assert answer(report=listed) == (
        found + " Opened from problem report r-1 (resolved). It names version 7, listed"
        " here. Version 9 resolved it."
    )
    unlisted = ro.OpenedReport("r-1", "open", "7")
    assert answer(reports_other=1, report=unlisted) == (
        found + " 1 problem report on this item names no revision listed here."
        " Opened from problem report r-1 (open). It names version 7, which is not among"
        " the revisions listed."
    )
    by_content = ro.OpenedReport("r-1", "open", "7", listed=True)
    assert answer(report=by_content) == (
        found + " Opened from problem report r-1 (open). It names version 7, whose content"
        " is listed here."
    )
    assert answer(report=ro.OpenedReport("r-1", "taken")).endswith(
        " Opened from problem report r-1 (taken). It names no version."
    )
    assert ro.names_listed_version([A, None, B], V2) is True
    assert ro.names_listed_version([A, None], V2) is False
    assert ro.names_listed_version([A], 0) is False

    report = ro.OpenedReport("r-1", "open")
    assert ro.no_item_statement(ro.REPORT_NOT_FOUND, None) == (
        "No problem report with this id was found in this namespace."
    )
    assert ro.no_item_statement(ro.REPORT_NAMES_NO_ITEM, report) == (
        "Problem report r-1 (open) names no item, so no served revision can be listed for it."
    )
    assert ro.no_item_statement(ro.REPORT_NAMES_A_MIRRORED_COPY, report) == (
        "Problem report r-1 (open) is about a mirrored copy, which has no read record in"
        " this namespace."
    )


def test_an_opened_report_is_listed_by_the_rule_that_counts_it() -> None:
    """The sentence of an answer opened from a report says the report names a listed
    revision exactly when the counts of the same answer tie it to one. Fails when a
    report tied by its hash reads as not listed, or one at a version two revisions hold
    reads as listed."""
    from server.tasks.app import revision_runs as h

    both = [Revision(H1, (V1, V2)), Revision(H2, (V2, V3))]
    # Revision A's hash at a version no listed revision holds names A.
    assert ro.names_listed_revision([A], V2, H1) is True
    # A version two listed revisions hold names neither.
    assert ro.names_listed_revision(both, V2, H3) is False
    assert ro.names_listed_revision([A, None, B], V2, H3) is True
    assert ro.names_listed_revision([A, None], V2, H3) is False
    assert ro.names_listed_revision([A], 0, "") is False

    def sentence(revisions: list[Revision | None], version: int, sha256: str) -> str:
        """What the handler says of a stored report against `revisions`, once it agrees
        with the count of the same report."""
        row = {
            "report_id": "r-1",
            "state": "open",
            "target_version": version,
            "target_sha256": sha256,
            "resolution_revision": "",
        }
        opened = h._opened(row, revisions)
        counted = ro.report_counts(revisions, [_report("r-1", version, sha256)])
        assert opened.listed is (counted.other == 0)
        return ro.report_statement(opened).removeprefix("Opened from problem report r-1 (open). ")

    assert sentence([A, B], V1, H1) == f"It names version {V1}, listed here."
    assert sentence([A, B], V2, H3) == f"It names version {V2}, listed here."
    # The row moved to a version no read was served at, with the content of revision A.
    assert sentence([A], V2, H1) == f"It names version {V2}, whose content is listed here."
    assert sentence(both, V2, H3) == (
        f"It names version {V2}, which is not among the revisions listed."
    )
    assert sentence([A], V3, H3) == (
        f"It names version {V3}, which is not among the revisions listed."
    )
    assert sentence([A], 0, "") == "It names no version."


def test_a_report_id_with_a_key_or_a_kind_is_refused_and_so_is_neither() -> None:
    from pydantic import ValidationError

    from server.tasks.api.models_revision import RunRevisionRunsInput

    def asked(**named: Any) -> RunRevisionRunsInput:
        return RunRevisionRunsInput(org="o", namespace="n", **named)

    by_report = asked(report_id="r-1")
    assert (by_report.report_id, by_report.key, by_report.kind) == ("r-1", "", "memory")
    assert asked(key=KEY).report_id == ""
    assert asked(key=KEY, kind="document").kind == "document"
    both = "name the item by kind and key, or a report by report_id, not both"
    for named in (
        {"report_id": "r-1", "key": KEY},
        # A kind the caller set is refused beside a report, the default one included.
        {"report_id": "r-1", "kind": "document"},
        {"report_id": "r-1", "kind": "memory"},
        {"report_id": "r-1", "key": KEY, "kind": "memory"},
    ):
        with pytest.raises(ValidationError, match=both):
            asked(**named)
    for named in ({}, {"key": ""}, {"kind": "document"}, {"report_id": ""}):
        with pytest.raises(ValidationError, match="name the item by key, or a report by report_id"):
            asked(**named)
    with pytest.raises(ValidationError):
        asked(report_id="r" * 65)


def test_a_failed_read_of_the_reports_fails_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """The item has receipts and the read of its reports fails. Fails when the call
    answers, as it would with report counts of zero for a read that did not happen."""
    from server.core.errors import BackendUnavailableError
    from server.knowledge.app import record_writes
    from server.knowledge.store import reports as reports_store
    from server.tasks.api.models_revision import RunRevisionRunsInput
    from server.tasks.app import revision_runs as h

    async def pairs(*_a: Any, **_k: Any) -> list[ServedPair]:
        return [_pair(V1, H1)]

    async def counted(*_a: Any, **_k: Any) -> list[Any]:
        return [_counts()]

    async def namespaces(org: str, namespace: str, named: list[str]) -> list[str]:
        return [namespace]

    async def administers(org: str, namespace: str) -> bool:
        return True

    read: list[tuple[Any, ...]] = []

    async def refused(*item: Any, limit: int, **_k: Any) -> list[dict[str, Any]]:
        read.append((*item, limit))
        raise BackendUnavailableError("the reports could not be read; retry")

    monkeypatch.setattr(h, "readable_namespaces", namespaces)
    monkeypatch.setattr(h, "get_client", lambda: None)
    monkeypatch.setattr(h.receipt_reads, "revision_pairs", pairs)
    monkeypatch.setattr(h.receipt_reads, "revision_counts", counted)
    monkeypatch.setattr(record_writes, "maintainer", administers)
    monkeypatch.setattr(reports_store, "item_report_refs", refused)

    with pytest.raises(BackendUnavailableError):
        asyncio.run(
            h.handle_run_revision_runs(RunRevisionRunsInput(org="o", namespace=TEAM, key=KEY))
        )
    # One statement, for one more report than an answer counts.
    assert read == [("o", TEAM, MEMORY, KEY, ro.REPORTS_READ + 1)]
