"""The pure rules of run links: the `Loom-Run:` trailer, the order of link sources, and
the rule that resolves a pending commit to a pull request."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta, timezone

import pytest

from server.code.domain.run_links import (
    COMMITTED_AFTER,
    COMMITTED_BEFORE,
    SOURCE_RANK,
    TRAILER_IDS,
    BranchPr,
    Decision,
    Evidence,
    Marker,
    PendingCommit,
    branches_match,
    commit_time,
    decide,
    marked_pr,
    strongest_source,
    trailer_run_ids,
)

T0 = datetime(2030, 3, 1, 12, 0, 0)
SHA = "a" * 40


def _ev(**over: object) -> Evidence:
    base: dict[str, object] = {
        "markers": {},
        "by_branch": {},
        "by_head": {},
        "first_parent": set(),
        "merge_shas": set(),
        "trunk": "main",
    }
    return Evidence(**(base | over))  # type: ignore[arg-type]


def _row(branch: str = "feat/x", at: datetime = T0, sha: str = SHA) -> PendingCommit:
    return PendingCommit(namespace="ns", run_id="r1", sha=sha, branch=branch, at=at)


# ------------------------------------------------------------------ trailers


def test_one_trailer_names_its_run() -> None:
    assert trailer_run_ids("Fix the thing\n\nLoom-Run: run-abc_1.2:x\n") == ["run-abc_1.2:x"]


def test_several_trailers_are_distinct_in_order_and_capped() -> None:
    ids = [f"r{i}" for i in range(TRAILER_IDS + 3)]
    body = "\n".join(f"Loom-Run: {i}" for i in [*ids[:2], ids[0], *ids[2:]])
    assert trailer_run_ids(body) == ids[:TRAILER_IDS]


def test_a_trailer_counts_only_at_line_start_and_within_its_bounds() -> None:
    assert trailer_run_ids("see Loom-Run: r1") == []
    assert trailer_run_ids("Loom-Run: two words") == []
    assert trailer_run_ids("Loom-Run: " + "x" * 129) == []
    assert trailer_run_ids("Loom-Run: " + "x" * 128) == ["x" * 128]


def test_a_crlf_body_reads_as_a_lf_one() -> None:
    assert trailer_run_ids("Body\r\n\r\nLoom-Run: r1\r\nLoom-Run: r2 \r\n") == ["r1", "r2"]


# ------------------------------------------------------------------ sources


@pytest.mark.parametrize(("a", "b"), list(itertools.combinations(SOURCE_RANK, 2)))
def test_the_stronger_of_every_pair_of_sources_wins(a: str, b: str) -> None:
    assert strongest_source([b, a]) == a == strongest_source([a, b])


def test_an_unknown_source_ranks_last_and_none_is_empty() -> None:
    assert strongest_source(["whatever", "direct"]) == "direct"
    assert strongest_source(["whatever"]) == ""
    assert strongest_source([]) == ""


PLUS_2 = timezone(timedelta(hours=2))


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        (None, None),
        (datetime(1, 1, 1, tzinfo=UTC), None),  # a zero time
        (datetime(1, 1, 1, tzinfo=PLUS_2), None),  # before year 1 in UTC
        (T0 - COMMITTED_BEFORE - timedelta(seconds=1), None),
        (T0 + COMMITTED_AFTER + timedelta(seconds=1), None),
        (T0 - COMMITTED_BEFORE, T0 - COMMITTED_BEFORE),
        (T0 + COMMITTED_AFTER, T0 + COMMITTED_AFTER),
        (datetime(2030, 3, 1, 13, 0, 0, 123456, PLUS_2), datetime(2030, 3, 1, 11, 0, 0, 123000)),
    ],
)
def test_a_commit_time_is_kept_only_near_its_report(
    sent: datetime | None, stored: datetime | None
) -> None:
    assert commit_time(sent, T0) == stored


def test_branches_match_in_any_case_or_when_either_is_unknown() -> None:
    assert branches_match("Feat/X", "feat/x")
    assert branches_match("", "feat/x") and branches_match("feat/x", "")
    assert not branches_match("feat/x", "feat/y")


# ------------------------------------------------------------------ rules


def test_rule_a_an_explicit_marker_on_the_branch() -> None:
    ev = _ev(
        markers={("ns", "r1"): [Marker(7, "feat/x", "explicit"), Marker(9, "other", "explicit")]},
        by_branch={"feat/x": [BranchPr(8, T0 + timedelta(hours=1))]},
    )
    assert decide(_row(), ev) == Decision(7, "explicit")


@pytest.mark.parametrize("branch", ["feat/x", ""])
def test_rule_a_a_named_pr_merged_before_the_commit_takes_none_of_it(branch: str) -> None:
    """Run r1 named #10, #10 squash merged at T0, and r1 went on committing on a branch
    re-created with the same name, or named #10 with no branch known: a later commit is
    not #10's and resolves by the next rule. One made before the merge, or in its second,
    is #10's, and so is any while #10's merge is unknown."""
    merged = Marker(10, branch, "explicit", T0)
    ev = _ev(
        markers={("ns", "r1"): [merged]},
        by_branch={"feat/x": [BranchPr(11, T0 + timedelta(hours=2))]},
    )
    assert decide(_row(at=T0 + timedelta(hours=1)), ev) == Decision(11, "branch")
    assert decide(_row(at=T0), ev) == Decision(10, "explicit")
    assert decide(_row(at=T0 - timedelta(hours=1)), ev) == Decision(10, "explicit")
    open_pr = _ev(markers={("ns", "r1"): [Marker(10, branch, "explicit")]})
    assert decide(_row(at=T0 + timedelta(days=9)), open_pr) == Decision(10, "explicit")


def test_one_marker_of_several_that_can_hold_the_commit_names_its_pr() -> None:
    later = T0 + timedelta(hours=1)
    marks = [Marker(10, "feat/x", "explicit", T0), Marker(12, "feat/x", "explicit")]
    assert marked_pr(marks, "feat/x", later) == 12
    assert marked_pr(marks, "feat/x", T0 - timedelta(hours=1)) is None
    assert marked_pr(marks, "feat/y", later) is None


def _trailer(pr: int, branch: str = "", merged: timedelta = timedelta(hours=1)) -> Marker:
    """A trailer naming run r1 on `pr`, merged `merged` after T0."""
    return Marker(pr, branch, "trailer", T0 + merged)


def test_rule_b_a_trailer_on_a_pr_merged_from_the_branch_after_the_commit() -> None:
    assert decide(_row(), _ev(markers={("ns", "r1"): [_trailer(5)]})) == Decision(5, "trailer")
    on_branch = _ev(markers={("ns", "r1"): [_trailer(6, "Feat/X")]})
    assert decide(_row(), on_branch) == Decision(6, "trailer")
    # Merged in the second the commit was made: the commit can be in it.
    same_second = _ev(markers={("ns", "r1"): [_trailer(7, merged=timedelta(0))]})
    assert decide(_row(), same_second) == Decision(7, "trailer")


@pytest.mark.parametrize(
    "trailer",
    [
        _trailer(5, merged=-timedelta(seconds=1)),  # merged before the commit
        _trailer(5, "feat/a"),  # merged from another branch
        Marker(5, "", "trailer"),  # no merge time known
    ],
)
def test_rule_b_a_trailer_that_cannot_hold_the_commit_matches_nothing(trailer: Marker) -> None:
    assert decide(_row(), _ev(markers={("ns", "r1"): [trailer]})) is None


def test_a_runs_merged_pr_never_takes_its_later_commits() -> None:
    """Run r1's PR #10 from feat/a squash merged at T0, its trunk commit carrying r1's
    trailer. r1's later commits on another branch, on the trunk and at a PR's head resolve
    by branch, as a direct push and by head; a commit made on feat/a before the merge
    still resolves to #10."""
    ev = _ev(
        markers={("ns", "r1"): [Marker(10, "feat/a", "trailer", T0)]},
        by_branch={"feat/b": [BranchPr(11, T0 + timedelta(hours=2))]},
        by_head={"c" * 40: {12}},
        first_parent={"b" * 40},
    )
    later = T0 + timedelta(hours=1)
    assert decide(_row("feat/b", later), ev) == Decision(11, "branch")
    assert decide(_row("main", later, "b" * 40), ev) == Decision(0, "direct")
    assert decide(_row("feat/c", later, "c" * 40), ev) == Decision(12, "sha")
    assert decide(_row("", later), ev) is None
    assert decide(_row("feat/a", T0 - timedelta(hours=1)), ev) == Decision(10, "trailer")


def test_ambiguous_markers_skip_to_the_next_rule() -> None:
    ev = _ev(
        markers={
            ("ns", "r1"): [Marker(7, "", "explicit"), Marker(9, "", "explicit"), _trailer(11)]
        },
    )
    assert decide(_row(), ev) == Decision(11, "trailer")
    both = _ev(markers={("ns", "r1"): [_trailer(5), _trailer(6)]}, by_head={SHA: {12}})
    assert decide(_row(), both) == Decision(12, "sha")
    elsewhere = _ev(markers={("ns-b", "r1"): [_trailer(5)]})
    assert decide(_row(), elsewhere) is None


def test_rule_c_picks_the_first_pr_merged_after_the_commit_on_a_reused_branch() -> None:
    ev = _ev(
        by_branch={
            "feat/x": [
                BranchPr(3, T0 - timedelta(days=10)),  # an older PR on the same name
                BranchPr(20, T0 + timedelta(days=3)),
                BranchPr(14, T0 + timedelta(hours=2)),
            ]
        }
    )
    assert decide(_row(branch="Feat/X"), ev) == Decision(14, "branch")


def test_rule_c_links_a_commit_made_before_its_pr_was_opened() -> None:
    # Pushed, then the PR opened in the browser and squash merged: no open time is read.
    ev = _ev(by_branch={"feat/x": [BranchPr(30, T0 + timedelta(days=1))]})
    assert decide(_row(at=T0 - timedelta(days=2)), ev) == Decision(30, "branch")


def test_two_prs_merged_in_the_same_second_match_none() -> None:
    at = T0 + timedelta(hours=1)
    ev = _ev(by_branch={"feat/x": [BranchPr(1, at), BranchPr(2, at)]})
    assert decide(_row(), ev) is None


def test_a_commit_on_the_trunk_or_with_no_branch_never_matches_by_branch() -> None:
    ev = _ev(by_branch={"main": [BranchPr(1, T0 + timedelta(1))], "": [BranchPr(2, T0)]})
    assert decide(_row(branch="Main"), ev) is None
    assert decide(_row(branch=""), ev) is None


def test_rule_d_the_pr_whose_head_is_the_commit() -> None:
    assert decide(_row(branch=""), _ev(by_head={SHA: {44}})) == Decision(44, "sha")
    assert decide(_row(branch=""), _ev(by_head={SHA: {44, 45}})) is None


def test_rule_e_a_trunk_commit_in_no_pr_only_when_no_earlier_rule_matched() -> None:
    on_trunk = _ev(first_parent={SHA})
    assert decide(_row(branch="main"), on_trunk) == Decision(0, "direct")
    merge_commit = _ev(first_parent={SHA}, merge_shas={SHA})
    assert decide(_row(branch="main"), merge_commit) is None
    earlier = _ev(first_parent={SHA}, by_head={SHA: {50}})
    assert decide(_row(branch="main"), earlier) == Decision(50, "sha")


def test_nothing_known_leaves_the_commit_pending() -> None:
    assert decide(_row(), _ev()) is None
