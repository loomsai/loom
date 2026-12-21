"""A copied tracker record keeps upstream identities and complete cursor boundaries."""

from datetime import UTC, datetime, timedelta

import pytest

from server.tracker.domain import github_feed as feed
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.item_ids import item_id

NOW = datetime(2025, 1, 2, tzinfo=UTC)


def item(number: int, seconds: int = 0, **fields):
    return {
        "id": number + 100,
        "number": number,
        "title": "Retention decision",
        "body": "Keep an explicit retention period.",
        "user": {"login": "reader"},
        "created_at": NOW.isoformat(),
        "updated_at": (NOW + timedelta(seconds=seconds)).isoformat(),
        **fields,
    }


def test_copied_item_matches_contract_identity_and_defaults():
    row = feed.item_row("widgets/repo", item(7), is_pr=False)
    assert row["source_id"] == "widgets/repo#7" and row["upstream_id"] == ""
    assert row["id"] == item_id("issue", "widgets/repo#7")
    assert row["author"] == "reader" and row["number"] == 7
    assert row["closed_at"] == datetime(1970, 1, 1, tzinfo=UTC)
    assert row["labels"] == [] and row["is_private"] == 0
    assert row["triage_clean_on"] == [] and row["triage_component"] == ""
    assert row["updated_at"] == NOW
    assert row["has_test"] is None


def test_pr_keeps_merge_metadata_and_leaves_review_evidence_unknown():
    row = feed.item_row(
        "widgets/repo",
        item(
            7,
            merged_at=NOW.isoformat(),
            state="closed",
            base={"ref": "main"},
            requested_reviewers=[{"login": "maintainer"}],
            additions=8,
            deletions=2,
        ),
        is_pr=True,
    )
    assert row["state"] == "merged" and row["is_merged"] == 1
    assert row["reviewers"] == [] and row["base_branch"] == "main"
    assert row["review_requests_test"] is None and row["has_test"] is None
    assert row["additions"] == 8 and row["deletions"] == 2


@pytest.mark.parametrize("is_pr", [False, True])
def test_a_fed_item_names_every_column_an_item_table_reads(is_pr):
    row = feed.item_row("widgets/repo", item(7), is_pr=is_pr)
    assert set(row) == set(COLUMNS_READ["github_prs" if is_pr else "github_issues"])


@pytest.mark.parametrize("is_pr,family", [(False, "issue"), (True, "change")])
def test_a_fed_item_keeps_its_id_through_a_transfer_or_a_visibility_change(is_pr, family):
    """The id follows the host's node id, which a transfer or a visibility change keeps."""
    before = feed.item_row("widgets/repo", item(7, node_id="I_kwAB7"), is_pr=is_pr)
    moved = feed.item_row("widgets/other", item(3, node_id="I_kwAB7"), is_pr=is_pr)
    assert before["upstream_id"] == moved["upstream_id"] == "I_kwAB7"
    assert before["id"] == moved["id"] == item_id(family, "I_kwAB7")
    assert before["source_id"] != moved["source_id"]


def test_full_budget_replays_last_incomplete_timestamp():
    batch = [item(n, 1 if n < 60 else 2) for n in range(100)]
    boundary = NOW + timedelta(seconds=1)
    assert feed.next_cursor(batch, complete=False, previous=NOW) == boundary
    with pytest.raises(feed.FeedCapacityError):
        feed.next_cursor(batch, complete=False, previous=boundary)
    assert feed.since_parameter(NOW) == "2025-01-01T23:59:59Z"


def test_dense_timestamp_refuses_silent_stall():
    with pytest.raises(feed.FeedCapacityError, match="timestamp"):
        feed.next_cursor([item(n) for n in range(100)], complete=False, previous=NOW)


def test_complete_scan_advances_and_empty_scan_preserves_checkpoint():
    assert feed.next_cursor([item(1, 2)], complete=True, previous=NOW) == NOW + timedelta(seconds=2)
    assert feed.next_cursor([], complete=True, previous=NOW) == NOW


def test_two_page_budget_progresses_while_replaying_the_final_page():
    backlog = [item(n, n) for n in range(1, 301)]
    first = feed.next_cursor(backlog[:200], complete=False, previous=NOW)
    assert first == NOW + timedelta(seconds=101)
    replay = [row for row in backlog if feed.timestamp(row["updated_at"]) >= first][:200]
    assert feed.next_cursor(replay, complete=False, previous=first) == NOW + timedelta(seconds=201)


@pytest.mark.parametrize("repo", ["../secret", "a/b/c", "a/%2f", "a/b?token=secret", "a/b\n"])
def test_repository_path_cannot_change_origin_or_endpoint(repo):
    with pytest.raises(feed.FeedInputError):
        feed.repository(repo)


def test_comment_parent_url_is_validated_without_following_it():
    row = feed.comment_row(
        "widgets/repo",
        {
            **item(1),
            "issue_url": "https://api.github.com/repos/widgets/repo/issues/7",
        },
        review=False,
    )
    assert row["item_number"] == 7 and row["comment_id"] == 101
    for url in (
        "https://evil.example/issues/7",
        "https://api.github.com/repos/widgets/other/issues/7",
        "https://api.github.com/REPOS/widgets/repo/issues/7",
        "https://api.github.com/repos/widgets/repo/ISSUES/7",
        "https://api.github.com/repos/widgets/repo/issues/7?secret=1",
        "https://api.github.com/repos/widgets/repo/issues/7#fragment",
        "https://api.github.com/repos/widgets/repo/issues/0",
    ):
        with pytest.raises(feed.FeedInputError):
            feed.comment_row("widgets/repo", {**item(1), "issue_url": url}, review=False)


@pytest.mark.parametrize("review", [False, True])
def test_comment_parent_accepts_registered_repository_case_difference(review):
    parent = "pull_request_url" if review else "issue_url"
    path = "pulls" if review else "issues"
    row = feed.comment_row(
        "Widgets/Repo",
        {
            **item(1),
            parent: f"https://api.github.com/repos/WIDGETS/REPO/{path}/7",
        },
        review=review,
    )
    assert row["item_number"] == 7 and row["comment_id"] == 101


def test_invalid_update_time_refuses_checkpoint_and_content():
    with pytest.raises(feed.FeedInputError):
        feed.item_row("widgets/repo", item(1, updated_at="bad-time"), is_pr=False)


@pytest.mark.parametrize("scope", ["team_feed.*", "`team_feed`.*"])
@pytest.mark.parametrize("upgrade", ["", ", ALTER ADD COLUMN, DROP VIEW"])
def test_writer_grants_accept_only_direct_record_and_metadata_authority(scope, upgrade):
    """`init` adds a column to an older record's item tables and replaces its views."""
    feed.writer_grants(
        [
            f"GRANT SELECT, INSERT, CREATE TABLE, CREATE VIEW{upgrade} ON {scope} TO writer",
            "GRANT SELECT ON system.columns TO writer",
        ],
        "team_feed",
    )


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["GRANT ALL ON team_feed.* TO writer"],
        ["GRANT SELECT ON system.* TO writer"],
        ["GRANT SELECT ON other.* TO writer"],
        ["GRANT SELECT ON team_feed.* TO writer WITH GRANT OPTION"],
        ["GRANT ALTER ON team_feed.* TO writer"],
        ["GRANT DROP TABLE ON team_feed.* TO writer"],
        ["GRANT reader_role TO writer"],
        ["GRANT SELECT ON team_feed.* TO writer", "GRANT ALL ON *.* TO writer"],
    ],
)
def test_writer_grants_refuse_unverifiable_or_excess_authority(lines):
    with pytest.raises(feed.FeedInputError, match="writer grants"):
        feed.writer_grants(lines, "team_feed")


@pytest.mark.parametrize("number", [True, 1.5, "1", -1, 2**64])
def test_item_identity_rejects_coercion_and_uint64_overflow(number):
    with pytest.raises(feed.FeedInputError, match="number"):
        feed.item_row("widgets/repo", item(1) | {"number": number}, is_pr=False)
