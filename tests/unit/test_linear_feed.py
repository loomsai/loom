"""A copied Linear team keeps contract identities and complete newest-first windows."""

from datetime import UTC, datetime, timedelta

import pytest

from server.tracker.domain import linear_feed as feed
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.item_ids import item_id

NOW = datetime(2025, 1, 2, tzinfo=UTC)
TEAM = "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
OTHER_TEAM = "0b7f6f55-5a3b-4b56-8f41-0c8e3f9e2d22"


def stamp(seconds: int = 0) -> str:
    return (NOW + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def issue(number=7, **fields):
    return {
        "id": "9c4e2f10-7d1a-4b3e-8a55-1f2e3d4c5b6a",
        "number": float(number),
        "title": "Retention decision",
        "description": "Keep an explicit retention period.",
        "priority": 2,
        "createdAt": stamp(),
        "updatedAt": stamp(5),
        "completedAt": None,
        "canceledAt": None,
        "state": {"type": "started"},
        "creator": {"displayName": "reader"},
        "assignee": {"displayName": "owner"},
        "labels": {"nodes": [{"name": "bug"}, {"name": "storage"}]},
        "relations": {"nodes": []},
        "team": {"id": TEAM},
        **fields,
    }


def comment(**fields):
    return {
        "id": "3a2b1c0d-1111-4222-8333-444455556666",
        "body": "Agreed.",
        "createdAt": stamp(),
        "updatedAt": stamp(6),
        "user": {"displayName": "reviewer"},
        "issue": {"number": 7, "trashed": False, "team": {"id": TEAM}},
        **fields,
    }


def test_issue_maps_onto_the_github_issue_contract():
    row = feed.item_row("acme/ENG", issue(), TEAM)
    assert row["source_id"] == "acme/ENG#7" and row["number"] == 7
    assert row["upstream_id"] == "9c4e2f10-7d1a-4b3e-8a55-1f2e3d4c5b6a"
    assert row["id"] == item_id("issue", "9c4e2f10-7d1a-4b3e-8a55-1f2e3d4c5b6a")
    assert row["url"] == "https://linear.app/acme/issue/ENG-7"
    assert row["title"] == "Retention decision"
    assert row["body"] == "Keep an explicit retention period."
    assert row["author"] == "reader" and row["assignees"] == ["owner"]
    assert row["labels"] == ["bug", "storage"] and row["severity_level"] == "major"
    assert row["created_at"] == NOW and row["updated_at"] == NOW + timedelta(seconds=5)
    assert row["closed_at"] == feed.EPOCH and row["state_reason"] == ""
    assert row["has_test"] is None and row["is_private"] == 0
    assert row["triage_component"] == "" and row["fix_versions"] == []


def test_a_fed_issue_names_every_column_an_issue_table_reads():
    row = feed.item_row("acme/ENG", issue(), TEAM)
    assert set(row) == set(COLUMNS_READ["github_issues"])


def test_an_issue_moved_to_another_team_keeps_its_id():
    """A move changes the issue's identifier and keeps its own id, which the item id follows."""
    moved = feed.item_row("acme/OPS", issue(number=3, team={"id": OTHER_TEAM}), OTHER_TEAM)
    assert moved["source_id"] == "acme/OPS#3"
    assert moved["id"] == feed.item_row("acme/ENG", issue(), TEAM)["id"]


def test_an_issue_without_its_own_id_follows_its_identifier():
    row = feed.item_row("acme/ENG", issue(id=None), TEAM)
    assert row["upstream_id"] == "" and row["id"] == item_id("issue", "acme/ENG#7")


def test_an_issue_of_another_team_is_refused():
    for team in ({"id": OTHER_TEAM}, None):
        with pytest.raises(feed.FeedInputError, match="team"):
            feed.item_row("acme/ENG", issue(team=team), TEAM)


def test_issue_cuts_text_and_omits_missing_people():
    row = feed.item_row(
        "acme/ENG",
        issue(title="t" * 2000, description="d" * 70000, creator=None, assignee=None),
        TEAM,
    )
    assert len(row["title"]) == 1024 and len(row["body"]) == 65536
    assert row["author"] == "" and row["assignees"] == []


@pytest.mark.parametrize(
    "priority,severity",
    [(0, ""), (1, "critical"), (2.0, "major"), (3, "medium"), (4, "low"), (5, ""), (True, "")],
)
def test_priority_maps_to_severity(priority, severity):
    assert feed.item_row("acme/ENG", issue(priority=priority), TEAM)["severity_level"] == severity


@pytest.mark.parametrize(
    "fields,closed,reason",
    [
        (dict(state={"type": "completed"}, completedAt=stamp(9)), 9, "completed"),
        (dict(state={"type": "canceled"}, canceledAt=stamp(8)), 8, "not_planned"),
        (
            dict(
                state={"type": "canceled"},
                canceledAt=stamp(8),
                relations={"nodes": [{"type": "related"}, {"type": "duplicate"}]},
            ),
            8,
            "duplicate",
        ),
        # A closed issue without its stamp closes at its update time.
        (dict(state={"type": "completed"}), 5, "completed"),
        (dict(state={"type": "backlog"}, completedAt=stamp(9)), None, ""),
    ],
)
def test_state_maps_to_closed_at_and_reason(fields, closed, reason):
    row = feed.item_row("acme/ENG", issue(**fields), TEAM)
    expected = feed.EPOCH if closed is None else NOW + timedelta(seconds=closed)
    assert row["closed_at"] == expected and row["state_reason"] == reason


@pytest.mark.parametrize("number", [1.5, "7", True, 0, -3, None])
def test_issue_number_must_be_a_whole_positive_value(number):
    with pytest.raises(feed.FeedInputError, match="number"):
        feed.item_row("acme/ENG", issue() | {"number": number}, TEAM)


@pytest.mark.parametrize(
    "repo", ["acme", "acme/ENG/1", "-acme/ENG", "acme/EN-G", "acme/ENG#1", "a/" + "K" * 17]
)
def test_repository_must_be_workspace_and_team_key(repo):
    with pytest.raises(feed.FeedInputError, match="workspace/TEAM"):
        feed.repository(repo)


def test_comment_keeps_its_parent_issue_and_folds_its_id():
    row = feed.comment_row(comment(), TEAM)
    assert row["item_number"] == 7 and row["review"] == 0
    assert row["comment_id"] == feed.folded_id("comment", comment()["id"])
    assert row["author"] == "reviewer" and row["body"] == "Agreed."
    assert row["updated_at"] == NOW + timedelta(seconds=6)


@pytest.mark.parametrize(
    "parent", [None, {"number": 7}, {"number": 7, "team": {"id": OTHER_TEAM}}, "issue"]
)
def test_comment_on_another_team_is_refused(parent):
    with pytest.raises(feed.FeedInputError, match="configured team"):
        feed.comment_row(comment(issue=parent), TEAM)


@pytest.mark.parametrize("value", [TEAM.upper(), "not-a-uuid", None, 7])
def test_folded_id_accepts_only_canonical_ids(value):
    with pytest.raises(feed.FeedInputError, match="id"):
        feed.folded_id("comment", value)


def test_folded_ids_are_stable_positive_and_separate_by_kind():
    team = feed.folded_id("team", TEAM)
    assert team == feed.folded_id("team", TEAM)
    assert team != feed.folded_id("comment", TEAM) != feed.folded_id("team", OTHER_TEAM)
    assert 0 < team < 2**64


def team_data(url_key="acme", key="ENG", archived=None, count=1):
    node = {"id": TEAM, "key": key, "archivedAt": archived}
    return {"organization": {"urlKey": url_key}, "teams": {"nodes": [node] * count}}


def test_team_identity_matches_the_workspace_ignoring_case_and_the_key_exactly():
    assert feed.team_identity("Acme/ENG", team_data()) == (feed.folded_id("team", TEAM), TEAM)
    with pytest.raises(feed.FeedInputError):
        feed.team_identity("acme/eng", team_data())


@pytest.mark.parametrize(
    "data",
    [
        team_data(url_key="other"),
        team_data(key="OPS"),
        team_data(archived=stamp()),
        team_data(count=0),
        team_data(count=2),
        {"teams": {"nodes": [{"id": TEAM, "key": "ENG"}]}},
        {"organization": {"urlKey": "acme"}, "teams": {"nodes": [{"id": "x", "key": "ENG"}]}},
    ],
)
def test_team_identity_refuses_unverifiable_teams(data):
    with pytest.raises(feed.FeedInputError):
        feed.team_identity("acme/ENG", data)


def rows(*seconds):
    return [{"updatedAt": stamp(s)} for s in seconds]


def test_first_window_reads_everything_and_complete_scan_advances_to_newest():
    assert feed.window(None) == (feed.EPOCH, feed.FAR_FUTURE)
    assert feed.next_window(None, rows(9, 4, 4), complete=True) == {
        "since": (NOW + timedelta(seconds=9)).isoformat()
    }
    state = {"since": NOW.isoformat()}
    assert feed.next_window(state, [], complete=True) is None


def test_spent_budget_backfills_down_then_resumes_from_the_first_turns_newest():
    first = feed.next_window(None, rows(9, 7, 5), complete=False)
    assert first == {
        "since": feed.EPOCH.isoformat(),
        "until": (NOW + timedelta(seconds=5)).isoformat(),
        "next": (NOW + timedelta(seconds=9)).isoformat(),
    }
    assert feed.window(first) == (feed.EPOCH, NOW + timedelta(seconds=5))
    second = feed.next_window(first, rows(5, 3, 2), complete=False)
    assert second == first | {"until": (NOW + timedelta(seconds=2)).isoformat()}
    assert feed.next_window(second, rows(2, 1), complete=True) == {"since": first["next"]}


def test_completed_backfill_resumes_even_when_its_window_is_empty():
    state = {"since": NOW.isoformat(), "until": stamp(5), "next": stamp(9)}
    assert feed.next_window(state, [], complete=True) == {"since": stamp(9)}


def test_one_timestamp_filling_the_budget_is_a_capacity_error():
    state = {"since": NOW.isoformat(), "until": stamp(5), "next": stamp(9)}
    with pytest.raises(feed.FeedCapacityError, match="max-pages"):
        feed.next_window(state, rows(5, 5, 5), complete=False)


def test_scan_that_is_not_newest_first_is_refused():
    with pytest.raises(feed.FeedInputError, match="newest first"):
        feed.next_window(None, rows(1, 2), complete=True)


def test_row_outside_the_window_is_refused():
    state = {"since": stamp(3)}
    with pytest.raises(feed.FeedInputError, match="outside its window"):
        feed.next_window(state, rows(4, 2), complete=True)


@pytest.mark.parametrize(
    "state", ["2025-01-02T00:00:00+00:00", {}, {"since": "x"}, {"since": stamp(), "until": stamp()}]
)
def test_malformed_state_is_refused(state):
    with pytest.raises(feed.FeedInputError):
        feed.window(state)


def _comment(**changes):
    issue = {"number": 7, "team": {"id": TEAM}} | changes.pop("issue", {})
    return dict(
        id="3a2b1c0d-1111-4222-8333-444455556666",
        body="said",
        user={"displayName": "Ada"},
        createdAt=stamp(),
        updatedAt=stamp(),
        issue=issue,
        **changes,
    )


@pytest.mark.parametrize(
    ("changes", "kept"),
    [
        ({}, True),
        ({"archivedAt": "2025-01-03T00:00:00.000Z"}, False),
        # Archived with its issue: kept.
        (
            {
                "archivedAt": "2025-01-05T00:00:00.000Z",
                "issue": {"archivedAt": "2025-01-05T00:00:00.000Z"},
            },
            True,
        ),
        # Deleted before its issue was archived: still deleted.
        (
            {
                "archivedAt": "2025-01-03T00:00:00.000Z",
                "issue": {"archivedAt": "2025-01-05T00:00:00.000Z"},
            },
            False,
        ),
        ({"issue": {"trashed": True}}, False),
    ],
)
def test_a_deleted_or_trashed_comment_keeps_its_id_and_loses_its_text(changes, kept):
    row = feed.comment_row(_comment(**changes), TEAM)
    assert row["comment_id"] == feed.folded_id("comment", "3a2b1c0d-1111-4222-8333-444455556666")
    assert (row["body"], row["author"]) == (("said", "Ada") if kept else ("", ""))


def test_a_trashed_issue_keeps_its_number_and_loses_what_it_said():
    row = feed.item_row(
        "acme/ENG",
        dict(
            number=7,
            title="t",
            description="d",
            trashed=True,
            creator={"displayName": "Ada"},
            assignee={"displayName": "Bo"},
            labels={"nodes": [{"name": "bug"}]},
            createdAt=stamp(),
            updatedAt=stamp(),
            team={"id": TEAM},
        ),
        TEAM,
    )
    assert row["source_id"] == "acme/ENG#7"
    assert [row[k] for k in ("title", "body", "author", "labels", "assignees")] == [
        "",
        "",
        "",
        [],
        [],
    ]


def test_an_issue_link_spells_the_workspace_as_linear_does():
    row = feed.item_row("Acme/ENG", issue(), TEAM)
    assert row["url"].startswith("https://linear.app/acme/issue/ENG-")
