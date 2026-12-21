"""A Linear team publishes through the shared feed engine as private rows only."""

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.clients.github_feed import Batch, FeedProviderError, FeedTokenRefused
from server.tracker.app import github_feed as app
from server.tracker.app import linear_feed
from server.tracker.domain import linear_feed as domain
from server.tracker.domain.github_feed import FeedInputError
from tests.unit.ch_fake import RecordingCH

OWNER = "00000000-0000-0000-0000-000000000001"
TARGET = "00000000-0000-0000-0000-000000000002"
TEAM = "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
NOW = datetime(2025, 1, 2, tzinfo=UTC)
TEAM_DATA = {
    "organization": {"urlKey": "acme"},
    "teams": {"nodes": [{"id": TEAM, "key": "ENG", "archivedAt": None}]},
}


def stamp(seconds):
    return (NOW + timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def env(monkeypatch):
    state = SimpleNamespace(
        row=None,
        provider="linear",
        version=2,
        writes=[],
        markers=[],
        events=[],
        records=[],
        purposes=[],
        marks=[],
        leases=[],
        stored_comments=[],
        asked_comments=[],
        comments_left=False,
    )

    async def put(ch, row):
        state.events.append("repository")
        state.row = dict(row)
        state.writes.append(dict(row))

    async def put_provider(ch, row):
        state.events.append("marker")
        state.markers.append(dict(row))
        state.provider = row["provider"]

    async def records(ch, table, rows, identity, repo):
        state.records.append((table, rows, identity, repo))

    @asynccontextmanager
    async def fence(name, **kwargs):
        state.leases.append(name)
        yield state.marks.append

    def seal(purpose, token):
        state.purposes.append(purpose)
        return "sealed:" + token

    async def owner(ch):
        return dict(org="team", owner_uuid=OWNER, schema_version=state.version)

    async def repository(ch, org, repo):
        return dict(state.row) if state.row else None

    async def provider(ch, org, repo):
        return state.provider if state.row or state.markers else None

    monkeypatch.setattr(app, "fenced", fence)
    monkeypatch.setattr(app, "seal", seal)
    monkeypatch.setattr(app, "resealed", lambda purpose, token: state.purposes.append(purpose))
    monkeypatch.setattr(app, "unseal", lambda purpose, token: token.removeprefix("sealed:"))
    monkeypatch.setattr(app.store, "clock", AsyncMock(return_value=NOW))
    monkeypatch.setattr(app.store, "owner", owner)
    monkeypatch.setattr(app.store, "database_uuid", AsyncMock(return_value=TARGET))
    monkeypatch.setattr(app.store, "repository", repository)
    monkeypatch.setattr(app.store, "provider", provider)
    monkeypatch.setattr(app.store, "put_provider", put_provider)
    monkeypatch.setattr(app.store, "put_repository", put)
    monkeypatch.setattr(app.store, "put_items", records)

    async def item_comments(ch, org, repo, numbers):
        if numbers:
            state.asked_comments.append(list(numbers))
        found = [c for c in state.stored_comments if c["item_number"] in numbers]
        return found, state.comments_left and bool(numbers)

    monkeypatch.setattr(app.store, "item_comments", item_comments)
    monkeypatch.setattr(linear_feed.client, "team", AsyncMock(return_value=TEAM_DATA))
    monkeypatch.setattr(linear_feed.client, "pages", AsyncMock(return_value=Batch([], True)))
    return state


async def configure(**kwargs):
    options = dict(
        org="team",
        owner_uuid=OWNER,
        repo="acme/eng",
        token="lin_api_key",
        allowed_repos={"acme/ENG"},
        provider_name="linear",
        open_repos=set(),
    )
    await app.configure(object(), **(options | kwargs))


async def sync():
    return await app.sync(
        object(), org="team", owner_uuid=OWNER, repo="acme/ENG", allowed_repos={"acme/ENG"}
    )


@pytest.mark.asyncio
async def test_configure_seals_the_key_and_marks_the_provider_before_the_row(env):
    await configure()
    assert env.markers == [
        app.identity("team", "process:tracker-linear-feed")
        | {"repository": "acme/ENG", "provider": "linear"}
    ]
    assert env.row["repository"] == "acme/ENG"
    assert env.row["repository_id"] == domain.folded_id("team", TEAM)
    assert env.row["is_private"] == 1 and env.row["available"] == 1
    assert env.row["token_enc"] == "sealed:lin_api_key"
    assert env.row["actor"] == "process:tracker-linear-feed"
    assert set(env.purposes) == {domain.SECRET_PURPOSE}
    # The marker lands before the repository's configuration.
    assert env.events[:2] == ["marker", "repository"]
    # The allowlist spelling is what the check sends.
    linear_feed.client.team.assert_awaited_once_with("lin_api_key", "ENG")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,match",
    [
        (dict(open_repos={"ACME/eng"}), "restricted namespaces"),
        (dict(repo="acme/widgets-repo", allowed_repos={"acme/widgets-repo"}), "workspace/TEAM"),
        (dict(provider_name="jira"), "unknown feed provider"),
    ],
)
async def test_configure_refuses_before_any_provider_request(env, change, match):
    with pytest.raises(FeedInputError, match=match):
        await configure(**change)
    linear_feed.client.team.assert_not_awaited()
    assert not env.writes and not env.markers


@pytest.mark.asyncio
async def test_version_one_record_refuses_a_linear_repository(env):
    env.version = 1
    with pytest.raises(FeedInputError, match="rerun init"):
        await configure()
    linear_feed.client.team.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,requested", [("github", "linear"), ("linear", "github")])
async def test_configure_refuses_another_provider_before_any_request(
    env, monkeypatch, stored, requested
):
    await configure()
    env.provider = stored
    metadata = AsyncMock()
    monkeypatch.setattr(app.provider, "metadata", metadata)
    with pytest.raises(FeedInputError, match="another provider"):
        await configure(provider_name=requested)
    metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_github_repository_configured_meanwhile_is_refused_untouched(env):
    async def raced(*_a, **_k):
        # A GitHub configure of the same name lands while the Linear team is read.
        env.provider = "github"
        env.row = {"repository": "acme/ENG", "repository_id": 7, "revision": "1"}
        return TEAM_DATA

    linear_feed.client.team.side_effect = raced
    with pytest.raises(FeedInputError, match="another provider"):
        await configure()
    assert env.row == {"repository": "acme/ENG", "repository_id": 7, "revision": "1"}
    assert not env.writes and not env.markers


@pytest.mark.asyncio
async def test_unmarked_repository_on_an_upgraded_record_is_a_github_one(env):
    await configure()
    env.markers.clear()
    env.provider = None
    with pytest.raises(FeedInputError, match="another provider"):
        await configure()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        TEAM_DATA | {"teams": {"nodes": []}},
        TEAM_DATA | {"organization": {"urlKey": "other"}},
        TEAM_DATA
        | {"teams": {"nodes": [{"id": TEAM, "key": "ENG", "archivedAt": NOW.isoformat()}]}},
    ],
)
async def test_failed_team_check_hides_the_configured_team(env, monkeypatch, data):
    await configure()
    monkeypatch.setattr(linear_feed.client, "team", AsyncMock(return_value=data))
    with pytest.raises(FeedInputError, match="team identity"):
        await sync()
    assert env.row["available"] == 0 and env.row["visible_until"] == app.domain.EPOCH
    assert not env.records


@pytest.mark.asyncio
async def test_sync_publishes_private_issues_and_comments_and_saves_windows(env, monkeypatch):
    await configure()
    issues = [
        dict(number=2, title="kept", createdAt=stamp(0), updatedAt=stamp(9), team={"id": TEAM}),
        dict(
            number=3,
            title="gone",
            trashed=True,
            createdAt=stamp(0),
            updatedAt=stamp(8),
            team={"id": TEAM},
        ),
    ]
    comments = [
        dict(
            id="3a2b1c0d-1111-4222-8333-444455556666",
            body="reply",
            createdAt=stamp(0),
            updatedAt=stamp(7),
            issue={"number": 2, "team": {"id": TEAM}},
        ),
        dict(
            id="3a2b1c0d-1111-4222-8333-444455557777",
            body="on a trashed issue",
            createdAt=stamp(0),
            updatedAt=stamp(6),
            issue={"number": 3, "trashed": True, "team": {"id": TEAM}},
        ),
        # Archived on its own: deleted.
        dict(
            id="3a2b1c0d-1111-4222-8333-444455558888",
            body="deleted",
            archivedAt=stamp(5),
            createdAt=stamp(0),
            updatedAt=stamp(5),
            issue={"number": 2, "team": {"id": TEAM}},
        ),
        # Archived with its issue: kept.
        dict(
            id="3a2b1c0d-1111-4222-8333-444455559999",
            body="archived with its issue",
            archivedAt=stamp(5),
            createdAt=stamp(0),
            updatedAt=stamp(5),
            issue={"number": 4, "archivedAt": stamp(5), "team": {"id": TEAM}},
        ),
    ]
    pages = AsyncMock(side_effect=[Batch(issues, True), Batch(comments, False)])
    monkeypatch.setattr(linear_feed.client, "pages", pages)
    # A comment the record already holds for the issue that is now trashed.
    earlier = dict(comment_id=11, item_number=3, review=0, created_at=NOW, updated_at=NOW)
    env.stored_comments = [earlier]
    assert await sync() == {"items": 2, "comments": 4}
    assert env.asked_comments == [[3]]
    assert [call.args[1:5] for call in pages.await_args_list] == [
        ("items", TEAM, app.domain.EPOCH, domain.FAR_FUTURE),
        ("comments", TEAM, app.domain.EPOCH, domain.FAR_FUTURE),
    ]
    (issue_table, issue_rows, identity, repo), (blank_table, blank_rows, _, _), *rest = env.records
    ((comment_table, comment_rows, _, _),) = rest
    # The trashed issue's stored comment is rewritten without its text.
    assert (blank_table, blank_rows) == (
        "feed_comments",
        [earlier | {"body": "", "author": "", "is_private": 1}],
    )
    assert (issue_table, comment_table, repo) == ("feed_issues", "feed_comments", "acme/ENG")
    # A trashed issue and a deleted comment are written without their text.
    assert [(row["source_id"], row["title"]) for row in issue_rows] == [
        ("acme/ENG#2", "kept"),
        ("acme/ENG#3", ""),
    ]
    assert [(row["item_number"], row["body"]) for row in comment_rows] == [
        (2, "reply"),
        (3, ""),
        (2, ""),
        (4, "archived with its issue"),
    ]
    assert all(row["is_private"] == 1 for row in issue_rows + comment_rows)
    assert identity["actor"] == "process:tracker-linear-feed"
    assert identity["source_class"] == "imported"
    assert json.loads(env.row["cursors"]) == {
        "items": {"since": stamp(9)},
        "comments": {"since": app.domain.EPOCH.isoformat(), "until": stamp(5), "next": stamp(7)},
    }


@pytest.mark.asyncio
async def test_sync_scans_the_saved_window(env, monkeypatch):
    await configure()
    saved = {"since": stamp(1), "until": stamp(5), "next": stamp(7)}
    env.row["cursors"] = json.dumps({"items": saved})
    pages = AsyncMock(return_value=Batch([], True))
    monkeypatch.setattr(linear_feed.client, "pages", pages)
    await sync()
    assert pages.await_args_list[0].args[3:5] == (
        NOW + timedelta(seconds=1),
        NOW + timedelta(seconds=5),
    )
    assert json.loads(env.row["cursors"])["items"] == {"since": stamp(7)}


@pytest.mark.asyncio
async def test_comment_on_another_team_hides_without_writing(env, monkeypatch):
    await configure()
    stray = dict(
        id="3a2b1c0d-1111-4222-8333-444455556666",
        createdAt=stamp(0),
        updatedAt=stamp(7),
        issue={"number": 2, "team": {"id": str(uuid.uuid4())}},
    )
    pages = AsyncMock(side_effect=[Batch([], True), Batch([stray], True)])
    monkeypatch.setattr(linear_feed.client, "pages", pages)
    with pytest.raises(FeedInputError, match="configured team"):
        await sync()
    assert env.row["available"] == 0
    assert not any(rows for _, rows, _, _ in env.records)


@pytest.mark.asyncio
async def test_provider_failure_hides_and_keeps_the_cursor(env, monkeypatch):
    await configure()
    monkeypatch.setattr(
        linear_feed.client, "pages", AsyncMock(side_effect=FeedProviderError("Linear feed x"))
    )
    with pytest.raises(FeedProviderError):
        await sync()
    assert env.row["available"] == 0 and env.row["cursors"] == "{}"


@pytest.mark.asyncio
@pytest.mark.parametrize("refusing", ["team", "pages"])
async def test_a_refused_key_hides_the_team_and_asks_once(env, monkeypatch, refusing):
    await configure()
    refusal = AsyncMock(side_effect=FeedTokenRefused("Linear feed CredentialRefused"))
    team = refusal if refusing == "team" else AsyncMock(return_value=TEAM_DATA)
    pages = refusal if refusing == "pages" else AsyncMock(return_value=Batch([], True))
    monkeypatch.setattr(linear_feed.client, "team", team)
    monkeypatch.setattr(linear_feed.client, "pages", pages)
    with pytest.raises(FeedTokenRefused):
        await sync()
    # A Linear key has nothing to renew it: the refused request is not sent again.
    assert team.await_count == 1
    assert pages.await_count == (1 if refusing == "pages" else 0)
    assert env.row["available"] == 0 and env.row["cursors"] == "{}"
    assert env.row["token_enc"] == "sealed:lin_api_key"
    assert not any(rows for _, rows, _, _ in env.records)


@pytest.mark.asyncio
async def test_sync_checks_the_team_with_the_configured_spelling(env):
    await configure()
    linear_feed.client.team.reset_mock()
    # A turn given another spelling still asks Linear for the allowlist's team key.
    await app.sync(
        object(), org="team", owner_uuid=OWNER, repo="acme/eng", allowed_repos={"acme/ENG"}
    )
    assert {call.args for call in linear_feed.client.team.await_args_list} == {
        ("lin_api_key", "ENG")
    }


@pytest.mark.asyncio
async def test_a_changed_team_id_hides_the_team_and_refuses(env):
    await configure()
    other = "7a2e4d2f-3c0b-4d58-8b3f-1e7a3a2c9b22"
    moved = {**TEAM_DATA, "teams": {"nodes": [{"id": other, "key": "ENG", "archivedAt": None}]}}
    linear_feed.client.team.return_value = moved
    with pytest.raises(FeedInputError, match="identity changed"):
        await sync()
    assert env.row["available"] == 0
    linear_feed.client.pages.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_linear_team_takes_the_records_one_writer_lease(env):
    await configure()
    await sync()
    assert set(env.leases) == {app._key(TARGET)}


@pytest.mark.asyncio
async def test_a_large_rewrite_keeps_the_cursor_until_it_is_done(env, monkeypatch):
    await configure()
    issues = [
        dict(
            number=3,
            title="gone",
            trashed=True,
            createdAt=stamp(0),
            updatedAt=stamp(8),
            team={"id": TEAM},
        )
    ]
    pages = AsyncMock(side_effect=[Batch(issues, True), Batch([], True)])
    monkeypatch.setattr(linear_feed.client, "pages", pages)
    env.stored_comments = [
        dict(comment_id=11, item_number=3, review=0, created_at=NOW, updated_at=NOW)
    ]
    env.comments_left = True
    saved = {"since": stamp(1)}
    env.row = env.row | {"cursors": json.dumps({"items": saved})}
    await sync()
    # A part was rewritten; the items cursor stays, so the next turn repeats the scan,
    # and the comments stream still runs.
    assert any(rows and rows[0]["body"] == "" for _, rows, _, _ in env.records)
    assert json.loads(env.row["cursors"])["items"] == saved
    assert [call.args[1] for call in pages.await_args_list] == ["items", "comments"]


@pytest.mark.asyncio
async def test_sync_reads_a_first_linear_configure_landing_between_its_reads(env, monkeypatch):
    await configure()
    configured = dict(env.row)
    # Before the row is read: a record still at version 1, no marker and no row; init and
    # the first Linear configure (marker, then row) land as sync reads the row.
    env.version, env.row, env.markers = 1, None, []
    read = app.store.repository

    async def landing(ch, org, repo):
        if env.row is None:
            env.version, env.row, env.provider = 2, configured, "linear"
            env.markers.append({"provider": "linear"})
        return await read(ch, org, repo)

    monkeypatch.setattr(app.store, "repository", landing)
    await sync()
    assert [call.args[1] for call in linear_feed.client.pages.await_args_list] == [
        "items",
        "comments",
    ]
    assert env.row["available"] == 1


def _record(env):
    """The record's client for the document statements: its issues and comments are the
    rows the turns published, and its documents the rows they inserted."""
    ch = RecordingCH()

    def published(table, key):
        rows = {}
        for name, items, _identity, _repo in env.records:
            if name == table:
                rows |= {row[key]: row for row in items}
        return [row for _key, row in sorted(rows.items())]

    def among(table, key, column, named="numbers"):
        return lambda sql, params: [
            row for row in published(table, key) if row[column] in params[named]
        ]

    def public(sql, params):
        stored = {row["number"]: row for row in ch.inserted("feed_documents")}
        numbers = sorted(n for n, row in stored.items() if not row["is_private"])
        return [{"number": n} for n in numbers if n > params["after"]][: params["limit"]]

    ch.on("FROM feed_issues FINAL", among("feed_issues", "number", "number"))
    # The comments of an issue are read as keys by issue number, then as rows by key.
    comments = "feed_comments", "comment_id"
    ch.on("SELECT comment_id FROM feed_comments FINAL", among(*comments, "item_number"))
    ch.on("FROM feed_comments FINAL", among(*comments, "comment_id", "ids"))
    ch.on("AS now_ms", lambda sql, params: [{"now_ms": len(ch.calls), "prior_ms": 0}])
    ch.on("SELECT number FROM feed_documents FINAL", public)
    return ch


@pytest.mark.asyncio
async def test_a_version_4_record_holds_a_linear_teams_issues_as_private_documents(
    env, monkeypatch
):
    await configure()
    env.version = 4
    ch = _record(env)
    issues = [
        dict(
            number=2,
            title="kept",
            description="Issue body",
            createdAt=stamp(0),
            updatedAt=stamp(9),
            team={"id": TEAM},
        ),
        dict(
            number=3,
            title="gone",
            description="Trashed body",
            trashed=True,
            createdAt=stamp(0),
            updatedAt=stamp(8),
            team={"id": TEAM},
        ),
    ]
    reply = dict(
        id="3a2b1c0d-1111-4222-8333-444455556666",
        body="reply",
        user={"displayName": "Ada"},
        createdAt=stamp(1),
        updatedAt=stamp(7),
        issue={"number": 2, "team": {"id": TEAM}},
    )
    scans = [Batch(issues, True), Batch([reply], True), Batch([], True), Batch([], True)]
    monkeypatch.setattr(linear_feed.client, "pages", AsyncMock(side_effect=scans))
    turn = dict(org="team", owner_uuid=OWNER, repo="acme/ENG", allowed_repos={"acme/ENG"})
    assert await app.sync(ch, **turn) == {"items": 2, "comments": 1}
    written = ch.inserted("feed_documents")
    # The items stream composes both issues; the comments stream composes issue 2 again.
    assert [row["number"] for row in written] == [2, 3, 2]
    first, gone, live = written
    # A Linear issue is headed by its team key and its team.
    head = "ENG-2 kept\nTeam: acme/ENG\nState: open\nAuthor: unknown\nOpened: 2025-01-02"
    assert first["body"] == head + "\n\nIssue body"
    assert first["labels"] == ["repository:acme/ENG"]
    assert live["body"] == first["body"] + "\n\nAda commented at 2025-01-02T00:00:01Z:\nreply"
    assert (live["item_id"], live["title"], live["deleted"]) == ("acme/ENG#2", "kept", 0)
    assert live["link"] == "https://linear.app/acme/issue/ENG-2"
    # A trashed issue's row is a deleted document with no text.
    assert (gone["item_id"], gone["title"], gone["body"], gone["labels"], gone["deleted"]) == (
        "acme/ENG#3",
        "",
        "",
        ["repository:acme/ENG"],
        1,
    )
    for row in written:
        assert (row["is_private"], row["visibility_checked_at"]) == (1, NOW)
        assert (row["actor"], row["source_class"]) == ("process:tracker-linear-feed", "imported")
        assert (row["org"], row["repository"]) == ("team", "acme/ENG")
    # Each stream's publication looks for documents stored public. It finds none, so no
    # statement reads a body to write a document again.
    looked = "SELECT number FROM feed_documents FINAL"
    assert len(ch.statements(looked)) == 2
    assert not ch.statements("INSERT INTO feed_documents")
    # A second private turn with nothing changed writes no document.
    assert await app.sync(ch, **turn) == {"items": 0, "comments": 0}
    assert ch.inserted("feed_documents") == written
    assert len(ch.statements(looked)) == 4
    assert not ch.statements("INSERT INTO feed_documents")
    assert not ch.unused_routes()


async def _provider(repo="acme/ENG", owner_uuid=OWNER):
    return await app.feed_provider(object(), org="team", owner_uuid=owner_uuid, repo=repo)


@pytest.mark.asyncio
async def test_feed_provider_names_a_known_provider_or_none(env):
    """What a feed report names: the provider the repository is configured for, and no
    other text of the record's marker."""
    # Not configured: no row and no marker.
    assert await _provider() == ""
    await configure()
    assert await _provider() == "linear"
    # A repository configured without a marker predates the markers: GitHub.
    env.provider = None
    env.markers.clear()
    assert env.row is not None and await _provider() == "github"
    # The marker is the team's own row: a value that names no provider is not copied.
    env.provider = "other"
    assert await _provider() == ""
    # Another deployment's record answers nothing.
    with pytest.raises(FeedInputError, match="another deployment"):
        await _provider(owner_uuid=TARGET)
