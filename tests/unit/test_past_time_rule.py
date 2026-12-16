"""The rule that decides what one key held at a record time K about a world time V:
each case names the defect that fails it."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from server.core.past_time import record_bound_ns
from server.memory.domain.past_time import Decision, decide, world_start

LIVE = frozenset({"active", "duplicate", "conflicted"})
US = timedelta(microseconds=1)


def day(n: int, hour: int = 0) -> datetime:
    """A day of the test month, naive UTC as a DateTime column holds it."""
    return datetime(2026, 1, n, hour)


def k(n: int, hour: int = 0) -> int:
    return record_bound_ns(day(n, hour))


@dataclass(frozen=True)
class Row:
    version: int
    value: str = "A"
    created_at: datetime = day(10)
    valid_at: datetime | None = None
    valid_to: datetime | None = None
    temporal_anchor: datetime | None = None
    invalid_at: datetime | None = None
    tombstoned_at: datetime | None = None
    expires_at: datetime | None = None
    status: str = "active"
    redacted_at: datetime | None = None
    redaction_reason: str = ""
    source_trace: str = ""


def ask(
    rows: list[Row], record_ns: int, world: datetime | None = None, **flags: object
) -> Decision[Row]:
    flags.setdefault("served", LIVE)
    flags.setdefault("ends_apply", False)
    return decide(rows, record_ns, world, **flags)  # type: ignore[arg-type]


def text(decision: Decision[Row]) -> str:
    """The value a caller would serve, or the verdict when it serves none."""
    if decision.verdict != "value":
        return decision.verdict
    assert decision.row is not None
    return decision.row.value


# A set to A from January 1, recorded January 10; then a correction of January 5 to 15
# to B, recorded January 20 as two rows: the correction and the head with its start moved.
R1 = Row(k(10), "A", valid_at=day(1))
R2 = Row(k(20), "B", valid_at=day(5), valid_to=day(15), source_trace="amend:5f0c")
R3 = Row(k(20) + 40, "A", valid_at=day(15))
ORACLE = [R2, R3, R1]


def test_oracle_five_rows() -> None:
    """The five questions of the oracle, and the version that answers each."""
    assert text(ask(ORACLE, k(9), day(7))) == "no_recorded_assertion"
    assert ask(ORACLE, k(12), day(7)).row is R1
    assert ask(ORACLE, k(21), day(7)).row is R2
    assert ask(ORACLE, k(21), day(3)).row is R1
    assert ask(ORACLE, k(21), day(17)).row is R3
    assert [text(ask(ORACLE, k(21), day(d))) for d in (3, 7, 17)] == ["A", "B", "A"]
    # The key's first write is after K: nothing was recorded, nothing was lost.
    assert text(ask(ORACLE, k(9), day(7), first_write=day(10))) == "no_recorded_assertion"
    whole = ask(ORACLE, k(21), day(7))
    assert (whole.valid_from, whole.valid_basis) == (world_start(R2)[0], "stated")
    assert not whole.cut and not whole.date_not_stated and whole.last_delete is None


def test_no_resumption_after_bounded_set() -> None:
    """A plain set of B for January 5 to 15 over A: after its end the content has
    ended. Fails when the older row answers again after the newer row's end."""
    a = Row(k(10), "A", valid_at=day(1))
    b = Row(k(20), "B", valid_at=day(5), valid_to=day(15))
    after = ask([a, b], k(21), day(17))
    assert after.verdict == "ended" and after.row is b
    assert [text(ask([a, b], k(21), day(d))) for d in (3, 7)] == ["A", "B"]
    # Before the set was recorded, A still answers for the same date.
    assert text(ask([a, b], k(12), day(17))) == "A"


def test_second_correction_keeps_first() -> None:
    """Two corrections side by side: a correction that does not cover V is skipped, not
    final. Fails when the later correction hides the earlier one."""
    a = Row(k(10), "A", valid_at=day(1))
    first = Row(k(20), "B", valid_at=day(5), valid_to=day(10), source_trace="amend:1")
    head1 = Row(k(20) + 40, "A", valid_at=day(10))
    second = Row(k(22), "C", valid_at=day(10), valid_to=day(15), source_trace="amend:2")
    head2 = Row(k(22) + 40, "A", valid_at=day(15))
    rows = [a, first, head1, second, head2]
    assert ask(rows, k(25), day(7)).row is first
    assert ask(rows, k(25), day(12)).row is second
    assert ask(rows, k(25), day(3)).row is a
    assert ask(rows, k(25), day(20)).row is head2
    # Between the two corrections the head of the first answers for the later span.
    assert ask(rows, k(21), day(12)).row is head1
    # A correction with no end covers nothing.
    open_ended = replace(second, valid_to=None)
    assert ask([a, first, head1, open_ended], k(25), day(12)).row is head1


def test_change_in_world_and_correction_differ() -> None:
    """A revision with a later start leaves the earlier text for the dates before it; a
    revision with the same start replaces it for every date."""
    a = Row(k(10), "A", valid_at=day(1))
    change = Row(k(20), "B", valid_at=day(10))
    assert [text(ask([a, change], k(21), day(d))) for d in (5, 10, 12)] == ["A", "B", "B"]
    correction = Row(k(20), "B", valid_at=day(1))
    assert [text(ask([a, correction], k(21), day(d))) for d in (1, 5, 12)] == ["B", "B", "B"]
    assert text(ask([a, correction], k(12), day(5))) == "A"


def test_judged_retirement_dated_by_invalid_at() -> None:
    """A judged retirement is stamped one above the row it retires and happened at
    `invalid_at`. Fails when the stamp dates it: K between the two must serve the row."""
    row = Row(k(10), "A", valid_at=day(1))
    retired_at = datetime(2026, 1, 15, 12, 0, 7)
    retirement = replace(row, version=row.version + 1, status="superseded", invalid_at=retired_at)
    rows = [retirement, row]
    for world in (None, day(12)):
        assert ask(rows, k(12), world).row is row
        assert ask(rows, record_bound_ns(retired_at - US), world).row is row
        at = ask(rows, record_bound_ns(retired_at), world)
        assert (at.verdict, at.row, at.status_dated) == ("withdrawn", retirement, True)
    # `invalid_at` holds whole seconds: the retirement counts from the start of its second.
    assert ask(rows, record_bound_ns(retired_at) - 999, None).verdict == "withdrawn"
    # A write drawn between the stamp and the retirement is newer than both.
    later = Row(k(13), "B", valid_at=day(1))
    assert ask([*rows, later], k(16)).row is later
    assert ask([*rows, later], k(12)).row is row


def test_a_judged_mark_with_no_time_counts_from_its_stamp_and_says_so() -> None:
    """A status mark stamped one above the row it marks, with no `invalid_at`, has no
    recorded time: fails when the answer claims its status is dated."""
    row = Row(k(10), "A", valid_at=day(1))
    mark = replace(row, version=row.version + 1, status="conflicted")
    marked = ask([row, mark], k(12))
    assert (marked.verdict, marked.row, marked.status_dated) == ("value", mark, False)
    assert ask([row], k(12)).status_dated
    edit = replace(row, version=row.version + 2, status="conflicted")
    assert ask([row, edit], k(12)).status_dated


def test_anonymized_key_marks_earlier_versions() -> None:
    """An expiry that anonymizes leaves the value in earlier versions: every version at
    or below the anonymized one is redacted, and a version written after it is served."""
    first = Row(k(10), "A", valid_at=day(1))
    edit = Row(k(12), "B", valid_at=day(1))
    gone = Row(k(14), "", valid_at=day(1), redaction_reason="expired:anonymize")
    again = Row(k(16), "D", valid_at=day(1))
    rows = [first, edit, gone, again]
    through = gone.version
    for record_ns, held in ((k(11), first), (k(13), edit), (k(15), gone)):
        for world in (None, day(5)):
            got = ask(rows, record_ns, world, anonymized_through=through)
            assert (got.verdict, got.row) == ("redacted", held)
    assert text(ask(rows, k(17), anonymized_through=through)) == "D"
    assert text(ask(rows, k(17), day(5), anonymized_through=through)) == "D"
    # Without the caller's bound the earlier text is a value: the bound is what marks it.
    assert text(ask(rows, k(11))) == "A"
    # A redacted version is never replaced by its neighbour.
    redacted = replace(edit, redacted_at=day(12))
    assert ask([first, redacted], k(13), day(5)).verdict == "redacted"


def test_half_open_ends() -> None:
    """Spans are half-open: V equal to the start is inside, V equal to `valid_to` is
    outside, for a plain row and for a bounded correction."""
    row = Row(k(10), "A", valid_at=day(5), valid_to=day(15))
    assert text(ask([row], k(20), day(5))) == "A"
    assert text(ask([row], k(20), day(5) - US)) == "no_recorded_assertion"
    assert text(ask([row], k(20), day(15) - US)) == "A"
    assert text(ask([row], k(20), day(15))) == "ended"
    base = Row(k(10), "A", valid_at=day(1))
    fix = Row(k(12), "B", valid_at=day(5), valid_to=day(15), source_trace="amend:1")
    assert [
        text(ask([base, fix], k(20), at)) for at in (day(5) - US, day(5), day(15) - US, day(15))
    ] == ["A", "B", "B", "A"]


def test_identical_content_twice() -> None:
    """Two versions with the same content are two versions: each answers in its own
    record span, and neither is folded into the other."""
    one = Row(k(10), "A", valid_at=day(1))
    two = Row(k(12), "A", valid_at=day(1))
    assert ask([one, two], k(11), day(5)).row is one
    assert ask([one, two], k(13), day(5)).row is two
    assert ask([one, two], k(13)).row is two
    assert ask([one, two], k(13), exact_version=one.version).row is one


def test_unknown_dates_use_first_write_and_say_so() -> None:
    """A version with no stated start holds from the time its text anchors to, else
    from the key's first write, and the answer says which. Fails when the basis is
    wrong, or when `stated_dates_only` serves the row or lets an older row answer."""
    undated = Row(k(12), "B", created_at=day(10))
    got = ask([undated], k(20), day(11))
    assert (got.verdict, got.valid_basis, got.valid_from) == (
        "value",
        "first_write",
        world_start(undated)[0],
    )
    assert text(ask([undated], k(20), day(9))) == "no_recorded_assertion"
    anchored = replace(undated, temporal_anchor=day(3))
    assert ask([anchored], k(20), day(4)).valid_basis == "anchor"
    stated = Row(k(10), "A", valid_at=day(1))
    for row in (undated, anchored):
        for world in (None, day(11)):
            held = ask([stated, row], k(20), world, stated_dates_only=True)
            assert (held.verdict, held.row, held.date_not_stated) == (
                "no_recorded_assertion",
                None,
                True,
            )
    kept = ask([stated], k(20), day(11), stated_dates_only=True)
    assert (kept.verdict, kept.valid_basis, kept.date_not_stated) == ("value", "stated", False)


def test_a_fact_that_ended_with_no_start_holds_until_its_end() -> None:
    """A fact said to have ended on a date, with no start given, anchors to that date
    and is first written after it: neither is its start, so it holds at every world time
    before its end and has ended at it, with no start and the basis it would have taken.
    Fails when such a stand-in is taken as the start, which no world time is inside."""
    ended = Row(k(20), "A", created_at=day(20), temporal_anchor=day(15), valid_to=day(15))
    got = ask([ended], k(21), day(1))
    assert (got.verdict, got.valid_from, got.valid_basis) == ("value", None, "anchor")
    assert text(ask([ended], k(21), day(15) - US)) == "A"
    assert text(ask([ended], k(21), day(15))) == "ended"
    unanchored = replace(ended, temporal_anchor=None)
    assert ask([unanchored], k(21), day(1)).valid_basis == "first_write"
    assert text(ask([unanchored], k(21), day(14))) == "A"
    # An anchor before the end is the start, as before.
    bounded = replace(ended, temporal_anchor=day(5))
    assert text(ask([bounded], k(21), day(4))) == "no_recorded_assertion"
    assert ask([bounded], k(21), day(6)).valid_from == world_start(bounded)[0]
    # A stated start is kept, even on the end day: it never holds, as before.
    stated = replace(ended, temporal_anchor=None, valid_at=day(15))
    assert text(ask([stated], k(21), day(1))) == "no_recorded_assertion"


def test_an_ended_revision_reaches_back_only_to_the_keys_first_write() -> None:
    """A revision that ended with no start, of a key first written before that end,
    holds from the key's first write. Fails when the anchor on the end is taken as the
    start: the revision then never answers before its end, and the older version answers
    at day 12."""
    older = Row(k(10), "A", created_at=day(10), valid_at=day(5))
    ended = Row(k(20), "B", created_at=day(10), temporal_anchor=day(15), valid_to=day(15))
    assert world_start(ended) == (
        world_start(replace(ended, temporal_anchor=None))[0],
        "first_write",
    )
    assert [text(ask([older, ended], k(21), day(d))) for d in (2, 7, 12, 15)] == [
        "no_recorded_assertion",
        "A",
        "B",
        "ended",
    ]


def test_a_later_version_with_no_known_start_answers_before_its_end() -> None:
    """A revision that held from an unknown time reads as one stated to hold from the
    earliest time: it answers at any date before its end, ahead of an older version's
    stated start, as a revision stated from an earlier date does, and no older version
    resumes after its end. Fails when it answers nothing before its end, so the key's
    newest belief is not served there."""
    older = Row(k(20), "A", created_at=day(20), valid_at=day(5))
    ended = Row(k(21), "B", created_at=day(20), temporal_anchor=day(15), valid_to=day(15))
    got = [text(ask([older, ended], k(22), day(d))) for d in (2, 7, 15)]
    assert got == ["B", "B", "ended"]
    assert ask([older, ended], k(22), day(7)).valid_from is None
    early = replace(ended, valid_at=day(1))
    assert [text(ask([older, early], k(22), day(d))) for d in (2, 7, 15)] == got
    unknown = Row(k(10), "A", created_at=day(20), temporal_anchor=day(15), valid_to=day(15))
    fix = Row(k(20), "B", valid_at=day(5), valid_to=day(10), source_trace="amend:1")
    copy = replace(unknown, version=k(20) + 2, valid_at=day(10))
    later = Row(k(22), "C", created_at=day(20), valid_to=day(8))
    got = [text(ask([unknown, fix, copy, later], k(23), day(d))) for d in (3, 7, 9)]
    assert got == ["C", "C", "ended"]


def test_a_status_change_on_a_fact_that_ended_with_no_start_answers_before_its_end() -> None:
    """A status change copies the version it changes, unknown start and all, so the copy
    answers wherever that version did, with its own status; so does a revision with no
    known start over it. Fails when the copy starts at its end and the version below
    answers with a status it no longer has."""
    first = Row(k(10), "A", created_at=day(30), temporal_anchor=day(15), valid_to=day(15))
    rejected = replace(first, version=k(11), status="rejected")
    assert text(ask([first, rejected], k(12), day(3))) == "withdrawn"
    proposed = replace(first, status="proposed")
    accepted = replace(first, version=k(11))
    assert text(ask([proposed, accepted], k(12), day(3))) == "A"
    moved_end = replace(first, version=k(11), value="B", temporal_anchor=day(25), valid_to=day(25))
    got = [text(ask([first, moved_end], k(12), day(d))) for d in (3, 20, 25)]
    assert got == ["B", "B", "ended"]


def test_an_amend_of_a_head_with_no_known_start_changes_only_its_span() -> None:
    """`memory.amend` moves the copy of a head with no known start to the span's end, and
    a copy an older build left unmoved reads from there too, so only the span's answers
    change. Fails when the copy answers inside the span and hides the correction."""
    older = Row(k(20), "A", created_at=day(20), valid_at=day(5))
    ended = Row(k(21), "B", created_at=day(20), valid_to=day(15))
    fix = Row(k(22), "C", valid_at=day(1), valid_to=day(3), source_trace="amend:1")
    days = (2, 4, 14)
    assert [text(ask([older, ended], k(23), day(d))) for d in days] == ["B", "B", "B"]
    for copy_start in (day(3), None):
        copy = replace(ended, version=k(22) + 2, valid_at=copy_start)
        got = [text(ask([older, ended, fix, copy], k(23), day(d))) for d in days]
        assert got == ["C", "B", "B"]
    # A head an older build started at its anchor, read here from the key's first write.
    head = Row(k(10), "A", created_at=day(1), temporal_anchor=day(15), valid_to=day(15))
    fix = Row(k(20), "B", valid_at=day(5), valid_to=day(10), source_trace="amend:1")
    copy = replace(head, version=k(20) + 2)
    assert [text(ask([head, fix, copy], k(21), day(d))) for d in (3, 7, 12)] == ["A", "B", "A"]


def test_an_unmoved_copy_of_an_ended_head_lets_its_correction_answer() -> None:
    """A copy above a correction that keeps its head's unknown start starts at its end:
    the correction answers inside its span and the head around it. Fails when the copy
    answers every date before its end and hides the correction."""
    unknown = Row(k(10), "A", created_at=day(20), temporal_anchor=day(15), valid_to=day(15))
    fix = Row(k(20), "B", valid_at=day(5), valid_to=day(10), source_trace="amend:1")
    copy = replace(unknown, version=k(20) + 40)
    assert [text(ask([unknown, fix, copy], k(21), day(d))) for d in (3, 7, 12, 15)] == [
        "A",
        "B",
        "A",
        "ended",
    ]


def test_a_correction_of_an_ended_head_answers_inside_its_span() -> None:
    """`memory.amend` re-emits the head above a correction, with a stated start at the
    span's end when the span ends after the head's start. Fails when the copy's start on
    its own end is dropped, so the copy hides the correction at every date before its
    end."""
    head = Row(k(10), "A", valid_at=day(1), valid_to=day(15))
    fix = Row(k(20), "B", valid_at=day(5), valid_to=day(15), source_trace="amend:1")
    copy = Row(k(20) + 40, "A", valid_at=day(15), valid_to=day(15))
    assert [text(ask([head, fix, copy], k(21), day(d))) for d in (3, 7, 15)] == [
        "A",
        "B",
        "ended",
    ]


def test_record_basis_serves_any_status_when_served_is_none() -> None:
    """On a record question the op passes what its own read with no time field applies:
    with no served set a head answers whatever its status, and a passed `valid_to`
    ends it only when ends apply."""
    for status in ("active", "superseded", "rejected", "proposed", "duplicate", "conflicted"):
        head = Row(k(10), "A", status=status)
        assert text(ask([head], k(12), served=None)) == "A"
        expected = "A" if status in LIVE else "withdrawn"
        assert text(ask([head], k(12))) == expected
    ended = Row(k(10), "A", valid_at=day(1), valid_to=day(11))
    assert text(ask([ended], k(12), served=None)) == "A"
    assert text(ask([ended], k(12), served=None, ends_apply=True)) == "ended"
    assert text(ask([ended], record_bound_ns(day(11) - US), ends_apply=True)) == "A"
    # A deleted head holds nothing, and names the delete.
    gone = Row(k(11), "A", tombstoned_at=day(11))
    deleted = ask([Row(k(10), "A"), gone], k(12), served=None)
    assert (deleted.verdict, deleted.row, deleted.last_delete) == (
        "no_recorded_assertion",
        None,
        gone,
    )
    assert text(ask([Row(k(10), "A"), gone], k(10), served=None)) == "A"


def test_expired_head_at_k_is_ended() -> None:
    """A head whose expiry had come by K held nothing then, on either basis: fails when
    it is served, or when an older row answers for it."""
    older = Row(k(10), "A", valid_at=day(1))
    head = Row(k(12), "B", valid_at=day(8), expires_at=day(15))
    rows = [older, head]
    for world in (None, day(9), day(3)):
        assert ask(rows, record_bound_ns(day(15) - US), world).verdict == "value"
        expired = ask(rows, k(15), world)
        assert (expired.verdict, expired.row) == ("ended", head)
        assert ask(rows, k(15), world, expiry_applies=False).verdict == "value"
    # A write after the expiry is a head that has not expired.
    renewed = Row(k(16), "C", valid_at=day(1))
    assert text(ask([*rows, renewed], k(17), day(9))) == "C"


def test_exact_version_ignores_later_rows() -> None:
    """A revision asked for by its stamp answers whatever came after it and whatever
    its status, end or expiry; an absent or deleted revision holds nothing."""
    first = Row(k(10), "A", status="rejected", valid_to=day(11), expires_at=day(11))
    edit = Row(k(12), "B")
    gone = Row(k(14), "B", tombstoned_at=day(14))
    rows = [first, edit, gone]
    got = ask(rows, first.version, exact_version=first.version, ends_apply=True)
    assert (got.verdict, got.row) == ("value", first)
    assert ask(rows, edit.version, exact_version=edit.version).row is edit
    assert text(ask(rows, gone.version, exact_version=gone.version)) == "no_recorded_assertion"
    assert text(ask(rows, k(11), exact_version=k(11))) == "no_recorded_assertion"
    redacted = replace(edit, redacted_at=day(13))
    assert ask([first, redacted], 0, exact_version=edit.version).verdict == "redacted"
    below = ask(rows, 0, exact_version=first.version, anonymized_through=edit.version)
    assert (below.verdict, below.row) == ("redacted", first)


def test_truncated_walk_reports_cut() -> None:
    """The caller read only the newest rows: a walk that ends without a decision says
    the answer was cut, because an unread version may decide."""
    newest = [Row(k(20), "C", valid_at=day(18)), Row(k(18), "B", valid_at=day(16))]
    cut = ask(newest, k(21), day(7), truncated=True)
    assert (cut.verdict, cut.cut) == ("no_recorded_assertion", True)
    whole = ask(newest, k(21), day(7))
    assert (whole.verdict, whole.cut) == ("no_recorded_assertion", False)
    # Every row read is above K: the head at K was not read.
    unread = ask(newest, k(12), truncated=True)
    assert (unread.verdict, unread.cut) == ("no_recorded_assertion", True)
    # A decision inside the rows read is whole, and a delete ends the walk for good.
    assert not ask(newest, k(21), day(17), truncated=True).cut
    gone = Row(k(17), "A", tombstoned_at=day(17))
    below_delete = ask([*newest, gone], k(21), day(7), truncated=True)
    assert (below_delete.verdict, below_delete.cut) == ("no_recorded_assertion", False)
    # The oldest row read may be a judged mark of an unread version one below it, so
    # the answer does not claim its status is dated. Fails when it does.
    first = Row(k(10), "A", valid_at=day(1))
    mark = replace(first, version=first.version + 1, status="conflicted")
    for world in (None, day(5)):
        assert not ask([first, mark, *newest], k(12), world).status_dated
        unknown = ask([mark, *newest], k(12), world, truncated=True)
        assert (unknown.verdict, unknown.row, unknown.status_dated) == ("value", mark, False)
        # With every version read there is none below it: its stamp came from the clock.
        assert ask([mark, *newest], k(12), world).status_dated
    assert not ask([mark, *newest], 0, exact_version=mark.version, truncated=True).status_dated
    # A version with its neighbour read below it answers as with every version read, and
    # a retirement carries its own time whatever was read.
    edit = replace(first, version=k(11), value="B")
    assert ask([first, edit, *newest], k(12), truncated=True).status_dated
    assert not ask([first, mark, *newest], k(12), truncated=True).status_dated
    retired = replace(mark, status="superseded", invalid_at=day(11))
    assert ask([retired, *newest], k(12), truncated=True).status_dated


def test_not_retained_needs_first_write_before_k() -> None:
    """No version at or before K is held. The key answers `not_retained` only when its
    first write lies a whole second before K, since `created_at` holds whole seconds;
    a later first write, or none known, is `no_recorded_assertion`, and inside the
    settle window the answer is `pending`."""
    rows = [Row(k(20), "B", created_at=day(10))]
    first_write = day(10)
    second_later = record_bound_ns(first_write + timedelta(seconds=1)) - 999
    for world in (None, day(12)):
        assert text(ask(rows, k(15), world, first_write=first_write)) == "not_retained"
        assert text(ask(rows, second_later, world, first_write=first_write)) == "not_retained"
        assert (
            text(ask(rows, second_later - 1, world, first_write=first_write))
            == "no_recorded_assertion"
        )
        assert text(ask(rows, k(15), world)) == "no_recorded_assertion"
        assert text(ask(rows, k(9), world, first_write=first_write)) == "no_recorded_assertion"
        assert text(ask(rows, k(15), world, first_write=first_write, settled=False)) == "pending"
        assert text(ask([], k(15), world, settled=False)) == "pending"
    # A counted row decides whatever the settle window says.
    assert text(ask(rows, k(21), settled=False)) == "B"


def test_change_kind_table() -> None:
    """The six rules of `change_kind`, one case each, and the ties between them: a
    wrong order of the rules fails a tie."""
    from server.memory.domain.past_time import CHANGE_KINDS, change_kind

    def kind(
        before: str | None,
        after: str,
        *,
        before_deleted: bool = False,
        after_deleted: bool = False,
        deleted_between: bool = False,
    ) -> str:
        return change_kind(
            before_status=before,
            before_deleted=before_deleted,
            after_status=after,
            after_deleted=after_deleted,
            deleted_between=deleted_between,
        )

    # 1. The after version is a delete, whatever came before.
    assert kind("active", "tombstoned", after_deleted=True) == "deleted"
    # 2. No counted version at the earlier time.
    assert kind(None, "active") == "added"
    assert kind(None, "proposed") == "added"
    # 3. Live again after a delete: the before version, or one between the two.
    assert kind("tombstoned", "active", before_deleted=True) == "restored"
    assert kind("active", "conflicted", deleted_between=True) == "restored"
    # 4. Live now, and not live before without a delete.
    assert kind("proposed", "active") == "added"
    assert kind("superseded", "conflicted") == "added"
    # 5. Live before, not live now.
    assert kind("active", "superseded") == "retired"
    assert kind("conflicted", "duplicate") == "retired"
    # 6. Otherwise.
    assert kind("active", "active") == "revised"
    assert kind("active", "conflicted") == "revised"
    assert kind("proposed", "rejected") == "revised"

    # Rule 1 before rule 2: a key written and deleted inside the window.
    assert kind(None, "tombstoned", after_deleted=True) == "deleted"
    # Rule 1 before rule 3: deleted, restored and deleted again.
    assert kind("active", "tombstoned", after_deleted=True, deleted_between=True) == "deleted"
    # Rule 2 before rule 3: a first write has no delete to be restored from.
    assert kind(None, "active", deleted_between=True) == "added"
    # Rule 3 before rule 4: a delete of a version that was not live.
    assert kind("proposed", "active", deleted_between=True) == "restored"
    # Rule 3 needs a live after version: a delete between two versions that are not live.
    assert kind("active", "superseded", deleted_between=True) == "retired"
    assert kind("tombstoned", "proposed", before_deleted=True) == "revised"
    # A deleted before version is not live, whatever status its row carries.
    assert kind("active", "superseded", before_deleted=True) == "revised"
    assert {
        kind(b, a, before_deleted=bd, after_deleted=ad, deleted_between=db)
        for b in (None, "active", "proposed")
        for a in ("active", "superseded")
        for bd in (False, True)
        for ad in (False, True)
        for db in (False, True)
    } == set(CHANGE_KINDS)


def test_a_version_records_a_retirement_dated_at_or_after_its_stamp() -> None:
    """A judged retirement is stamped one above the version it retires and dated later;
    a retirement written with its own stamp is dated in that second. A later write of
    a retired key carries the key's `invalid_at` forward: it records no retirement, and
    dating it by that time would put the write before it happened."""
    from datetime import UTC

    from server.memory.domain.past_time import retirement_time

    written = datetime(2030, 3, 1, 9, 0, 0)
    stamp = record_bound_ns(written)
    assert retirement_time(stamp, None) is None
    judged = written + timedelta(days=2)
    assert retirement_time(stamp + 1, judged) == judged.replace(tzinfo=UTC)
    # Stamped inside the second its `invalid_at` names: a whole-second column.
    assert retirement_time(stamp + 400_000_000, written) == written.replace(tzinfo=UTC)
    # A delete two days after the retirement carries the retirement's time.
    assert retirement_time(record_bound_ns(judged + timedelta(days=2)), judged) is None
    assert retirement_time(record_bound_ns(written + timedelta(seconds=1)), written) is None
