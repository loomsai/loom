"""The tracker feed writes one whole document per issue, composed from its stored rows."""

import argparse
import hashlib
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.cli import tracker_feed as cli
from server.knowledge.domain.discussion import DOCUMENT_MAX_BYTES
from server.tracker.app import github_feed as app
from server.tracker.domain import github_feed as domain
from server.tracker.domain import linear_feed as linear_domain
from server.tracker.store import github_feed as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH

OWNER = "00000000-0000-0000-0000-000000000001"
TARGET = "00000000-0000-0000-0000-000000000002"
NOW = datetime(2025, 1, 2, tzinfo=UTC)
# The head lines of `_issue()`: no labels and no author.
HEAD = "#1 Saved\nRepository: widgets/repo\nState: open\nAuthor: unknown\nOpened: 2025-01-02"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _issue(number=1, **data):
    """An issue row as the feed stores it."""
    stamp = NOW.isoformat()
    data = dict(number=number, title="Saved", created_at=stamp, updated_at=stamp) | data
    return domain.item_row("widgets/repo", data, is_pr=False) | {"is_private": 0}


def _comment(ident, at, body, *, number=1, author="octo", edited=None):
    """An issue comment row as the feed stores it."""
    return domain.comment_row(
        "widgets/repo",
        dict(
            id=ident,
            issue_url=f"https://api.github.com/repos/widgets/repo/issues/{number}",
            body=body,
            user={"login": author},
            created_at=at.isoformat(),
            updated_at=(edited or at).isoformat(),
        ),
        review=False,
    ) | {"is_private": 0}


def _document(issue, comments=(), *, private=False, observed=NOW, team=""):
    """The document of a repository's issue, or of a team's with `team`."""
    return domain.document_row(
        issue,
        list(comments),
        repo=team or "widgets/repo",
        container_label="Team" if team else "Repository",
        private=private,
        observed=observed,
        ignored=domain.Filters(),
    )


def test_a_document_holds_the_whole_body_and_every_comment():
    # The tracker view serves 32,768 characters of the body and 64 comments of 2,048.
    body = "é" * 50_000
    assert len(body.encode()) == 100_000
    comments = [
        _comment(n, NOW + timedelta(minutes=n), f"reply-{n:03d} " + "x" * 3000)
        for n in range(1, 201)
    ]
    issue = _issue(body=body, labels=[{"name": "bug"}, {"name": "ui"}])
    # Stored order is not time order.
    row = _document(issue, reversed(comments))
    text = row["body"]
    head = HEAD.replace("State: open", "State: open · Labels: bug, ui")
    assert text.startswith(head + "\n\n" + body + "\n\n")
    assert [text.index(c["body"]) for c in comments] == sorted(
        text.index(c["body"]) for c in comments
    )
    assert "octo commented at 2025-01-02T00:01:00Z:\nreply-001 " + "x" * 3000 in text
    assert row["comments_omitted"] == 0 and "not included" not in text
    assert (row["item_id"], row["number"], row["title"]) == ("widgets/repo#1", 1, "Saved")
    assert row["link"] == "https://github.com/widgets/repo/issues/1"
    assert (row["labels"], row["state"], row["deleted"]) == (
        ["repository:widgets/repo", "bug", "ui"],
        "open",
        0,
    )
    assert row["created_at"] == NOW and row["updated_at"] == NOW + timedelta(minutes=200)


def test_a_document_is_composed_by_the_shared_issue_composer():
    issue = _issue(
        body="Steps <!-- template prompt -->\n![Image](https://example.com/a.png)\nmore",
        labels=[{"name": "bug"}],
        user={"login": "ana"},
        closed_at=NOW.isoformat(),
        state_reason="not_planned",
    )
    comments = [
        _comment(2, NOW + timedelta(minutes=1), "<!-- nothing but a prompt -->"),
        _comment(1, NOW + timedelta(minutes=1), "first ![diagram](https://example.com/d.png)"),
        _comment(3, NOW + timedelta(minutes=2), "fixed", author="release[bot]"),
    ]
    row = _document(issue, reversed(comments))
    # Five head lines, the clean body, then each comment that holds text once clean,
    # oldest first and, at one time, in id order.
    assert row["body"] == (
        "#1 Saved\nRepository: widgets/repo\nState: closed (not_planned) · Labels: bug\n"
        "Author: ana\nOpened: 2025-01-02\n\nSteps \nmore\n\n"
        "octo commented at 2025-01-02T00:01:00Z:\nfirst diagram\n\n"
        "release[bot] commented at 2025-01-02T00:02:00Z:\nfixed"
    )
    assert row["content_sha256"] == hashlib.sha256(row["body"].encode()).hexdigest()
    assert row["labels"] == ["repository:widgets/repo", "bug"]
    assert (row["title"], row["state"], row["comments_omitted"]) == ("Saved", "closed", 0)
    assert row["updated_at"] == NOW + timedelta(minutes=2)


def test_a_team_issue_is_headed_by_its_key_and_its_team():
    team = "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
    issue = linear_domain.item_row(
        "acme/ENG",
        dict(
            number=12,
            title="Crash on start",
            description="Body",
            createdAt="2025-01-02T00:00:00.000Z",
            updatedAt="2025-01-02T00:00:05.000Z",
            state={"type": "started"},
            team={"id": team},
            creator={"displayName": "Ana Ruiz"},
        ),
        team,
    ) | {"is_private": 1}
    row = _document(issue, team="acme/ENG")
    assert row["body"] == (
        "ENG-12 Crash on start\nTeam: acme/ENG\nState: open\nAuthor: Ana Ruiz\n"
        "Opened: 2025-01-02\n\nBody"
    )
    assert row["labels"] == ["repository:acme/ENG"] and row["is_private"] == 1


def test_an_issue_with_no_comment_is_its_title_state_line_and_body():
    closed = _issue(body="Body", closed_at=NOW.isoformat(), state_reason="completed")
    head = HEAD.replace("State: open", "State: closed (completed)")
    assert _document(closed)["body"] == head + "\n\nBody"
    assert _document(closed)["state"] == "closed"
    assert _document(_issue())["body"] == HEAD


def test_over_the_bound_keeps_the_body_and_the_latest_comments_and_counts_the_rest():
    body = "b" * 60_000
    comments = [
        _comment(n, NOW + timedelta(minutes=n), f"reply-{n:02d} " + "y" * 60_000)
        for n in range(1, 81)
    ]
    row = _document(_issue(body=body), comments)
    text = row["body"]
    omitted = row["comments_omitted"]
    assert 0 < omitted < 80
    assert len(text.encode()) <= DOCUMENT_MAX_BYTES < 4_000_000
    assert body in text
    kept = [c for c in comments if c["body"] in text]
    # The latest comments, in time order, after the line that counts the rest.
    assert kept == comments[omitted:]
    assert f"\n\n{omitted} earlier comments are not included.\n\n" in text
    assert text.index("not included.") < text.index(kept[0]["body"])
    # One more comment would not fit.
    assert len(text.encode()) + len(comments[omitted - 1]["body"].encode()) > (DOCUMENT_MAX_BYTES)


def test_a_document_exactly_at_the_bound_keeps_every_comment():
    def comments(last):
        full = [_comment(n, NOW + timedelta(minutes=n), "y" * 64_000) for n in range(1, 61)]
        return [*full, _comment(61, NOW + timedelta(minutes=61), "z" * last)]

    short = len(_document(_issue(), comments(1))["body"].encode())
    last = 1 + DOCUMENT_MAX_BYTES - short
    assert 1 < last < 65_536
    row = _document(_issue(), comments(last))
    assert len(row["body"].encode()) == DOCUMENT_MAX_BYTES
    assert row["comments_omitted"] == 0 and "not included" not in row["body"]
    # One byte more, and the earliest comment gives way to the line that counts it.
    over = _document(_issue(), comments(last + 1))
    assert over["comments_omitted"] == 1
    assert "\n\n1 earlier comment is not included.\n\n" in over["body"]
    assert len(over["body"].encode()) <= DOCUMENT_MAX_BYTES


def test_the_hash_changes_when_a_comment_is_edited_and_not_otherwise():
    issue = _issue(body="Body")
    comments = [_comment(1, NOW, "first"), _comment(2, NOW + timedelta(minutes=1), "second")]
    first = _document(issue, comments)
    assert first["content_sha256"] == hashlib.sha256(first["body"].encode()).hexdigest()
    # Another observation and another stored order compose the same text.
    replay = _document(issue, reversed(comments), private=True, observed=NOW + timedelta(minutes=9))
    assert replay["content_sha256"] == first["content_sha256"]
    edited = _comment(2, NOW + timedelta(minutes=1), "second, corrected", edited=NOW)
    assert _document(issue, [comments[0], edited])["content_sha256"] != first["content_sha256"]


def test_a_retracted_issue_is_a_deleted_document_without_text():
    team = "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
    issue = linear_domain.item_row(
        "acme/ENG",
        dict(
            number=7,
            title="Retention decision",
            description="Issue body",
            trashed=True,
            createdAt="2025-01-02T00:00:00.000Z",
            updatedAt="2025-01-02T00:00:05.000Z",
            state={"type": "started"},
            team={"id": team},
        ),
        team,
    ) | {"is_private": 1}
    blank = _comment(1, NOW, "said before the trash") | {"body": "", "author": ""}
    row = _document(issue, [blank], private=True, team="acme/ENG")
    # The row keeps no label of the issue, only the repository tag every row carries.
    assert (row["deleted"], row["body"], row["title"], row["labels"]) == (
        1,
        "",
        "",
        ["repository:acme/ENG"],
    )
    assert row["item_id"] == "acme/ENG#7" and row["is_private"] == 1


def test_a_document_is_private_when_its_issue_or_a_comment_was_stored_private():
    comment = _comment(1, NOW, "reply")
    assert _document(_issue(), [comment])["is_private"] == 0
    assert _document(_issue() | {"is_private": 1}, [comment])["is_private"] == 1
    assert _document(_issue(), [comment | {"is_private": 1}])["is_private"] == 1
    observed = NOW + timedelta(seconds=30)
    row = _document(_issue(), [comment], private=True, observed=observed)
    assert (row["is_private"], row["visibility_checked_at"]) == (1, observed)


def test_the_tracker_views_are_unchanged():
    views = [store.item_view("github_issues"), store.item_view("github_prs")]
    views += [s for s in store.statements() if s.startswith("CREATE VIEW IF NOT EXISTS edges ")]
    assert len(views) == 3
    # The contract views a tracker source reads: the documents change none of them.
    assert hashlib.sha256("\n".join(views).encode()).hexdigest() == (
        "66e58ac1b7301761d70e939899972459b7056ab09c4648d20296c7bf11c50b3f"
    )
    assert set(store.VIEWS) == {"github_issues", "github_prs", "edges", "documents"}


@asynccontextmanager
async def _fence(name, **kwargs):
    yield lambda uncertain: None


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
async def test_initialize_creates_the_table_before_the_marker(monkeypatch, version):
    events = []
    stored = {"version": version}

    def insert(table, rows):
        events.append(rows[0]["schema_version"])
        stored["version"] = rows[0]["schema_version"]

    ch = SimpleNamespace(
        execute=AsyncMock(side_effect=lambda sql: events.append(sql.split(" (")[0])),
        insert=AsyncMock(side_effect=insert),
    )
    monkeypatch.setattr(app, "fenced", _fence)
    monkeypatch.setattr(app.store, "database_uuid", AsyncMock(return_value=TARGET))
    monkeypatch.setattr(app.store, "objects", AsyncMock(return_value=[{"name": "feed_owner"}]))
    monkeypatch.setattr(
        app.store, "owner_marker", AsyncMock(return_value=app.store.owner_tag("team", OWNER))
    )

    async def owner(ch):
        return dict(org="team", owner_uuid=OWNER, schema_version=stored["version"])

    monkeypatch.setattr(app.store, "owner", owner)
    rows = [{"repository": "widgets/repo", "cursors": json.dumps({"items": "x"})}]
    monkeypatch.setattr(app.store, "repositories", AsyncMock(return_value=rows))
    monkeypatch.setattr(
        app.store, "put_repository", AsyncMock(side_effect=lambda ch, row: events.append(row))
    )
    await app.initialize(ch, "team", OWNER)
    table = events.index("CREATE TABLE IF NOT EXISTS feed_documents")
    view = next(i for i, e in enumerate(events) if str(e).startswith("CREATE VIEW IF NOT EXISTS d"))
    # Every repository's rebuild starts again before the marker: a cut upgrade leaves the
    # older marker, so the next init repeats both.
    restarted = rows[0] | {"cursors": json.dumps({"documents": 0, "items": "x"})}
    assert table < view < events.index(restarted) < events.index(7) == len(events) - 1
    assert app.SCHEMA_VERSION == 7 and stored["version"] == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("build,record", [(5, 6), (4, 5), (3, 4)])
async def test_a_record_ahead_of_the_binary_is_refused(monkeypatch, build, record):
    monkeypatch.setattr(app, "SCHEMA_VERSION", build)
    monkeypatch.setattr(
        app.store,
        "owner",
        AsyncMock(return_value=dict(org="team", owner_uuid=OWNER, schema_version=record)),
    )
    reads = AsyncMock()
    monkeypatch.setattr(app.store, "repository", reads)
    options = dict(org="team", owner_uuid=OWNER, allowed_repos={"widgets/repo"})
    with pytest.raises(domain.FeedInputError, match="another deployment or schema"):
        await app.sync(object(), repo="widgets/repo", **options)
    with pytest.raises(domain.FeedInputError, match="another deployment or schema"):
        await app.documents(object(), repo=None, rebuild=True, **options)
    reads.assert_not_awaited()


@pytest.fixture
def record(monkeypatch):
    """A version-4 record in memory: one repository, its issues and its documents."""
    state = SimpleNamespace(
        version=4,
        row=app.identity("team")
        | dict(
            repository="widgets/repo",
            repository_id=7,
            owner_uuid=OWNER,
            token_enc="sealed-secret",
            is_private=0,
            available=1,
            visible_until=NOW + timedelta(seconds=app.VISIBILITY_TTL_S),
            cursors=json.dumps({"items": NOW.isoformat()}),
            max_pages=5,
            revision=uuid.uuid4(),
        ),
        issues={},
        batches=[],
        fail_at=None,
        marked=[],
    )

    async def owner(ch):
        return dict(org="team", owner_uuid=OWNER, schema_version=state.version)

    async def repository(ch, org, repo):
        return dict(state.row) if repo.lower() == state.row["repository"].lower() else None

    async def put_repository(ch, row):
        state.row = dict(row)

    async def issue_numbers(ch, org, repo, after, limit):
        return sorted(n for n in state.issues if n > after)[:limit]

    async def document_sources(ch, org, repo, numbers):
        return [state.issues[n] for n in numbers if n in state.issues], []

    async def put_documents(ch, rows, identity, repo):
        if len(state.batches) + 1 == state.fail_at:
            state.fail_at = None
            raise OSError("record unavailable")
        state.batches.append([row["number"] for row in rows])

    async def document_count(ch, org, repo):
        return len({number for batch in state.batches for number in batch})

    async def put_items(ch, table, rows, identity, repo):
        if table == "feed_issues":
            state.issues |= {row["number"]: row for row in rows}

    async def mark_documents_private(ch, org, repo, observed):
        state.marked.append(observed)

    monkeypatch.setattr(app.store, "put_items", put_items)
    monkeypatch.setattr(app.store, "mark_documents_private", mark_documents_private)
    monkeypatch.setattr(app, "fenced", _fence)
    monkeypatch.setattr(app, "resealed", lambda purpose, token: None)
    monkeypatch.setattr(app.store, "owner", owner)
    monkeypatch.setattr(app.store, "database_uuid", AsyncMock(return_value=TARGET))
    monkeypatch.setattr(app.store, "provider", AsyncMock(return_value="github"))
    monkeypatch.setattr(app.store, "repository", repository)
    monkeypatch.setattr(app.store, "put_repository", put_repository)
    monkeypatch.setattr(app.store, "issue_numbers", issue_numbers)
    monkeypatch.setattr(app.store, "document_sources", document_sources)
    monkeypatch.setattr(app.store, "put_documents", put_documents)
    monkeypatch.setattr(app.store, "document_count", document_count)
    monkeypatch.setattr(app.store, "private_documents", AsyncMock(return_value=set()))
    return state


async def _documents(repo="widgets/repo", *, rebuild=False, allowed=("widgets/repo",)):
    return await app.documents(
        object(),
        org="team",
        owner_uuid=OWNER,
        repo=repo,
        allowed_repos=set(allowed),
        rebuild=rebuild,
    )


@pytest.mark.asyncio
async def test_a_rebuild_cut_by_an_outage_resumes_from_its_cursor_and_writes_no_row_twice(record):
    record.issues = {n: _issue(n) for n in range(1, 1751)}
    record.fail_at = 3
    with pytest.raises(OSError):
        await _documents(rebuild=True)
    # Two batches landed, each followed by its cursor; the sync cursor is kept.
    assert json.loads(record.row["cursors"]) == {"documents": 1000, "items": NOW.isoformat()}
    assert await _documents() == {
        "repositories": {"widgets/repo": {"documents": 1000, "rebuild_cursor": 1000}},
        "schema_version": 4,
    }
    assert await _documents(rebuild=True) == {
        "repositories": {"widgets/repo": {"documents": 1750, "rebuild_cursor": None}},
        "schema_version": 4,
    }
    written = [number for batch in record.batches for number in batch]
    assert written == list(range(1, 1751))
    assert [len(batch) for batch in record.batches] == [500, 500, 500, 250]
    assert json.loads(record.row["cursors"]) == {"items": NOW.isoformat()}


@pytest.mark.asyncio
async def test_a_rebuild_of_a_repository_with_no_issue_writes_nothing(record):
    before = dict(record.row)
    assert await _documents(repo=None, rebuild=True, allowed=("widgets/repo", "widgets/idle")) == {
        "repositories": {"widgets/repo": {"documents": 0, "rebuild_cursor": None}},
        "schema_version": 4,
    }
    assert record.row == before and record.batches == []


@pytest.mark.asyncio
async def test_the_documents_command_refuses_what_it_cannot_serve(record):
    with pytest.raises(domain.FeedInputError, match="outside the registered source allowlist"):
        await _documents(repo="widgets/other")
    with pytest.raises(domain.FeedInputError, match="not configured"):
        await _documents(repo="widgets/idle", allowed=("widgets/repo", "widgets/idle"))
    record.version = 3
    with pytest.raises(domain.FeedInputError, match="predates issue documents; rerun init"):
        await _documents(rebuild=True)
    assert record.batches == []


@pytest.mark.asyncio
async def test_a_sync_that_fetched_before_a_rebuild_batch_publishes_after_it(record, monkeypatch):
    record.issues = {n: _issue(n) for n in range(1, 751)}
    # What a turn reads before it fetches from the provider.
    fetched = await app.store.repository(object(), "team", "widgets/repo")
    between = []

    @asynccontextmanager
    async def fence(name, **kwargs):
        yield lambda uncertain: None
        if not between:
            # The first batch released the lease: the turn publishes before the second.
            between.append(json.loads(record.row["cursors"]))
            await _publish("items", {"feed_issues": [_issue(900)]}, row=fetched)
            between.append(json.loads(record.row["cursors"]))

    monkeypatch.setattr(app, "fenced", fence)
    assert await _documents(rebuild=True) == {
        "repositories": {"widgets/repo": {"documents": 751, "rebuild_cursor": None}},
        "schema_version": 4,
    }
    # The publication kept the rebuild's cursor, and the rebuild resumed after it.
    assert between == [
        {"documents": 500, "items": NOW.isoformat()},
        {"documents": 500, "items": NOW.isoformat()},
    ]
    assert record.batches == [list(range(1, 501)), [900], [*range(501, 751), 900]]
    assert json.loads(record.row["cursors"]) == {"items": NOW.isoformat()}


@pytest.mark.asyncio
async def test_a_rebuild_keeps_the_repository_rows_revision(record):
    record.issues = {n: _issue(n) for n in range(1, 751)}
    revision = record.row["revision"]
    record.fail_at = 2
    with pytest.raises(OSError):
        await _documents(rebuild=True)
    assert json.loads(record.row["cursors"])["documents"] == 500
    assert record.row["revision"] == revision
    await _documents(rebuild=True)
    assert "documents" not in json.loads(record.row["cursors"])
    assert record.row["revision"] == revision


def test_the_documents_command_takes_a_source_and_an_optional_repository():
    parser = argparse.ArgumentParser()
    cli.register_tracker_feed(parser.add_subparsers())
    common = ["tracker-feed", "documents", "--org", "team", "--writer-user", "writer"]
    args = parser.parse_args([*common, "--source", "widgets"])
    assert (args.source, args.repo, args.rebuild) == ("widgets", None, False)
    args = parser.parse_args([*common, "--source", "widgets", "--repo", "a/b", "--rebuild"])
    assert (args.repo, args.rebuild, args.func) == ("a/b", True, cli._command)
    with pytest.raises(SystemExit):
        parser.parse_args(common)


async def _publish(stream, records, *, private=False, observed=NOW, row=None):
    """Publish one stream's scan; `row` is the repository row the turn read before it."""
    row = row or await app.store.repository(object(), "team", "widgets/repo")
    assert await app._publish(
        object(),
        app._PROVIDERS["github"],
        row,
        OWNER,
        TARGET,
        stream,
        domain.Scan(1, records, [], NOW.isoformat()),
        app._Observation(7, private, observed, ""),
    )


@pytest.mark.asyncio
async def test_a_sync_composes_the_documents_of_the_issues_it_changed(record):
    record.issues = {n: _issue(n) for n in (1, 2, 3)}
    await _publish("items", {"feed_issues": [_issue(4)], "feed_prs": [{"number": 5}]})
    # An issue comment names its issue; a review comment names a pull request.
    review = _comment(9, NOW, "inline", number=3) | {"review": 1}
    await _publish("comments", {"feed_comments": [_comment(8, NOW, "reply", number=2), review]})
    assert record.batches == [[4], [2]] and record.marked == []
    # A private observation marks the stored documents before it composes.
    observed = NOW + timedelta(minutes=5)
    await _publish("items", {"feed_issues": [_issue(1)]}, private=True, observed=observed)
    assert record.batches[2:] == [[1]] and record.marked == [observed]
    assert set(json.loads(record.row["cursors"])) == {"items", "comments"}


@pytest.mark.asyncio
async def test_a_record_without_the_document_table_syncs_without_documents(record):
    record.version = 3
    await _publish("items", {"feed_issues": [_issue(1)]}, private=True)
    assert record.batches == [] and record.marked == [] and 1 in record.issues


@pytest.mark.asyncio
async def test_the_comments_read_names_the_issues_found_and_no_pull_request():
    ch = RecordingCH()
    ch.on("FROM feed_issues FINAL", [_issue(1), _issue(4)])
    ch.on("SELECT comment_id FROM feed_comments FINAL", [{"comment_id": 8}])
    ch.on("FROM feed_comments FINAL", [_comment(8, NOW, "reply", number=4)])
    # 2 and 3 are pull requests: they name no issue row.
    issues, comments = await store.document_sources(ch, "team", "widgets/repo", [1, 2, 3, 4])
    assert [row["number"] for row in issues] == [1, 4] and len(comments) == 1
    (keys,) = ch.statements("SELECT comment_id FROM feed_comments FINAL")
    assert keys.params["numbers"] == [1, 4]
    # With no issue among the numbers, no comment is read.
    pulls = RecordingCH().on("FROM feed_issues FINAL", [])
    assert await store.document_sources(pulls, "team", "widgets/repo", [2, 3]) == ([], [])
    assert not pulls.statements("FROM feed_comments")


@pytest.mark.asyncio
async def test_the_comment_bodies_are_read_by_the_keys_found_and_not_by_issue_number(monkeypatch):
    monkeypatch.setattr(store, "COMMENT_BATCH", 2)
    ch = RecordingCH()
    ch.on("FROM feed_issues FINAL", [_issue(1)])
    ch.on("SELECT comment_id FROM feed_comments FINAL", [{"comment_id": n} for n in (9, 3, 7)])
    ch.on(
        "FROM feed_comments FINAL",
        lambda sql, params: [_comment(n, NOW, f"reply-{n}") for n in params["ids"]],
    )
    _issues, comments = await store.document_sources(ch, "team", "widgets/repo", [1])
    keys, *rows = ch.statements("FROM feed_comments FINAL")
    # `item_number` is outside the sort key: the read filtered on it names no body.
    assert "item_number IN {numbers:Array(UInt64)}" in keys.sql and "body" not in keys.sql
    # The bodies are read by key, filtered before the merge, in ascending batches.
    assert [read.params["ids"] for read in rows] == [[3, 7], [9]]
    assert [read.params["limit"] for read in rows] == [2, 1]
    for read in rows:
        filtered = read.sql.split("PREWHERE", 1)[1]
        assert "body" in read.sql and "comment_id IN {ids:Array(UInt64)}" in filtered
        assert "review = 0" in filtered and "item_number" not in filtered
    assert [comment["comment_id"] for comment in comments] == [3, 7, 9]
    # With no comment on the issues found, no body is read.
    bare = RecordingCH().on("FROM feed_issues FINAL", [_issue(1)])
    bare.on("SELECT comment_id FROM feed_comments FINAL", [])
    assert (await store.document_sources(bare, "team", "widgets/repo", [1]))[1] == []
    assert len(bare.statements("FROM feed_comments")) == 1


@pytest.mark.asyncio
async def test_a_private_mark_reads_the_public_keys_and_writes_only_those_documents():
    ch = RecordingCH()
    ch.on("SELECT number FROM feed_documents FINAL", [{"number": 4}, {"number": 9}], times=1)
    ch.on("AS now_ms", [{"now_ms": 1_000, "prior_ms": 2_000}])
    await store.mark_documents_private(ch, "team", "widgets/repo", NOW)
    (found,) = ch.statements("SELECT number FROM feed_documents FINAL")
    # The read that finds them names no column but the key and the classification.
    assert "body" not in found.sql and "*" not in found.sql
    assert (found.params["after"], found.params["limit"]) == (0, store.MARK_BATCH)
    (written,) = ch.statements("INSERT INTO feed_documents", kind="execute")
    assert "number IN {numbers:Array(UInt64)}" in written.sql
    assert written.params == dict(
        org="team",
        repo="widgets/repo",
        numbers=[4, 9],
        observed=int(NOW.timestamp()),
        version=2_001,
    )
    # With no document stored public the turn reads the keys and nothing else.
    none = RecordingCH().on("SELECT number FROM feed_documents FINAL", [])
    await store.mark_documents_private(none, "team", "widgets/repo", NOW)
    assert len(none.calls) == 1


@pytest.mark.asyncio
async def test_the_read_of_the_private_documents_names_their_keys_and_no_body():
    ch = RecordingCH().on("SELECT number FROM feed_documents FINAL", [{"number": 4}])
    assert await store.private_documents(ch, "team", "widgets/repo", [4, 9]) == {4}
    (read,) = ch.statements("SELECT number FROM feed_documents FINAL")
    # Under FINAL the filter that narrows the read names the sort key alone.
    assert (
        "PREWHERE org = {org:String} AND repository = {repo:String} "
        "AND number IN {numbers:Array(UInt64)} WHERE is_private = 1"
    ) in read.sql
    assert "body" not in read.sql and "*" not in read.sql
    assert read.params == dict(org="team", repo="widgets/repo", numbers=[4, 9], limit=2)
    # A batch that holds no issue reads nothing.
    none = RecordingCH()
    assert await store.private_documents(none, "team", "widgets/repo", []) == set()
    assert none.calls == []


# --- the statements, run on clickhouse-local ---------------------------------------------


def _value(item):
    if isinstance(item, datetime):
        return domain.utc(item).strftime("%Y-%m-%d %H:%M:%S.%f")
    return str(item)


class _Record(KeptCH):
    """The record's client: an insert is one statement, with times as its client sends them."""

    async def insert(self, table, rows, settings=None, **kwargs):
        columns = ", ".join(rows[0])
        data = "\n".join(json.dumps(row, default=_value) for row in rows)
        await self.execute(
            f"INSERT INTO {table} ({columns}) SELECT {columns} FROM format(JSONEachRow, $${data}$$)"
        )


IDENTITY = app.identity("team") | {"repository": "widgets/repo"}
VIEW = (
    "SELECT item_id, title, body, link, tags, changed_at, content_sha256, is_private, "
    "deleted, fresh_until FROM documents ORDER BY item_id"
)


@pytest.fixture
async def local(tmp_path):
    """A record on clickhouse-local with one public repository."""
    ch = _Record(tmp_path, *store.statements())
    await ch.insert("feed_owner", [app._owner_row("team", OWNER)])
    await ch.insert(
        "feed_repositories",
        [
            IDENTITY
            | dict(
                repository_id=7,
                owner_uuid=OWNER,
                available=1,
                visible_until=datetime(2100, 1, 1, tzinfo=UTC),
                cursors="{}",
                revision=uuid.uuid4(),
                version=NOW,
            )
        ],
    )
    return ch


async def _compose(ch, numbers, *, private=False, observed=NOW):
    spec = app._PROVIDERS["github"]
    await app._compose(
        ch, spec, IDENTITY, numbers, private=private, observed=observed, ignored=domain.Filters()
    )


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_pull_request_is_not_a_document(local):
    stamp = NOW.isoformat()
    pull = domain.item_row(
        "widgets/repo",
        dict(number=2, title="Change", body="pull body", created_at=stamp, updated_at=stamp),
        is_pr=True,
    )
    await local.insert("feed_issues", [_issue(body="Body") | IDENTITY])
    await local.insert("feed_prs", [pull | IDENTITY])
    replies = [_comment(1, NOW, "on the issue"), _comment(2, NOW, "on the pull", number=2)]
    review = _comment(3, NOW, "inline") | {"review": 1}
    await local.insert("feed_comments", [row | IDENTITY for row in (*replies, review)])
    await _compose(local, [1, 2])
    rows = await local.query_all(VIEW)
    assert [row["item_id"] for row in rows] == ["widgets/repo#1"]
    assert rows[0]["body"] == (
        HEAD + "\n\nBody\n\nocto commented at 2025-01-02T00:00:00Z:\non the issue"
    )
    assert rows[0]["link"] == "https://github.com/widgets/repo/issues/1"
    stored = await local.query_all(
        "SELECT actor, source_class, namespace, repository, toUInt32(number) AS number "
        "FROM feed_documents FINAL"
    )
    assert stored == [
        dict(
            actor="process:tracker-github-feed",
            source_class="imported",
            namespace="-",
            repository="widgets/repo",
            number=1,
        )
    ]


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_comments_of_an_issue_are_read_at_their_latest_version(local, monkeypatch):
    monkeypatch.setattr(store, "COMMENT_BATCH", 2)
    await local.insert("feed_issues", [_issue() | IDENTITY, _issue(2) | IDENTITY])
    stored = [_comment(n, NOW, f"reply-{n}") for n in (4, 5, 6)]
    # A review comment has its own key space, and another issue's comment its own issue.
    inline = _comment(5, NOW, "inline") | {"review": 1}
    other = _comment(7, NOW, "on the other issue", number=2)
    await local.insert(
        "feed_comments", [row | IDENTITY | {"version": NOW} for row in (*stored, inline, other)]
    )
    # A later version of two of the keys: an edit, and a rewrite without text.
    later = [stored[1] | {"body": "edited"}, stored[2] | {"body": "", "author": ""}]
    version = NOW + timedelta(seconds=1)
    await local.insert("feed_comments", [row | IDENTITY | {"version": version} for row in later])
    _issues, comments = await store.document_sources(local, "team", "widgets/repo", [1])
    read = sorted((int(row["comment_id"]), row["body"], row["author"]) for row in comments)
    assert read == [(4, "reply-4", "octo"), (5, "edited", "octo"), (6, "", "")]


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_view_serves_labels_and_state_as_tags_and_the_version_as_changed_at(local):
    labelled = _issue(labels=[{"name": "bug"}, {"name": "ui"}], closed_at=NOW.isoformat())
    await local.insert("feed_issues", [labelled | IDENTITY, _issue(2) | IDENTITY])
    await _compose(local, [1, 2])
    first = await local.query_all(VIEW)
    assert [row["tags"] for row in first] == [
        ["repository:widgets/repo", "bug", "ui", "state:closed"],
        ["repository:widgets/repo", "state:open"],
    ]
    versions = await local.query_all(
        "SELECT item_id, version FROM feed_documents FINAL ORDER BY item_id"
    )
    assert [row["changed_at"] for row in first] == [row["version"] for row in versions]
    # A later write of one issue moves that row's key and no other's.
    await local.insert("feed_comments", [_comment(1, NOW, "reply") | IDENTITY])
    await _compose(local, [1])
    second = await local.query_all(VIEW)
    assert second[0]["changed_at"] > first[0]["changed_at"]
    assert second[0]["content_sha256"] != first[0]["content_sha256"]
    assert second[1] == first[1]


@needs_clickhouse
@pytest.mark.asyncio
async def test_fresh_until_is_the_repositorys_visible_until(local):
    await local.insert("feed_issues", [_issue() | IDENTITY])
    await _compose(local, [1])
    row = await local.query_one(VIEW)
    assert row["fresh_until"] == datetime(2100, 1, 1)
    # A hidden repository keeps its rows and reads as stale.
    current = await store.repository(local, "team", "widgets/repo")
    await store.put_repository(local, current | {"available": 0, "visible_until": domain.EPOCH})
    hidden = await local.query_one(VIEW)
    assert hidden["fresh_until"] == datetime(1970, 1, 1) and hidden["body"] == row["body"]


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_private_repository_marks_its_rows_private(local):
    await local.insert("feed_issues", [_issue(1) | IDENTITY, _issue(2) | IDENTITY])
    await _compose(local, [1, 2])
    public = await local.query_all(VIEW)
    assert [row["is_private"] for row in public] == [0, 0]
    observed = NOW + timedelta(hours=1)
    await store.mark_documents_private(local, "team", "widgets/repo", observed)
    private = await local.query_all(VIEW)
    assert [row["is_private"] for row in private] == [1, 1]
    assert all(
        after["changed_at"] > before["changed_at"]
        for before, after in zip(public, private, strict=True)
    )
    assert [row["body"] for row in private] == [row["body"] for row in public]
    stored = await local.query_all(
        "SELECT is_private, visibility_checked_at FROM feed_documents FINAL ORDER BY number"
    )
    assert stored == [dict(is_private=1, visibility_checked_at=observed.replace(tzinfo=None))] * 2
    # With no public document left, a private turn writes none.
    count = "SELECT count() AS rows FROM feed_documents"
    before = await local.query_one(count)
    await store.mark_documents_private(local, "team", "widgets/repo", observed)
    assert await local.query_one(count) == before
    # The repository's own classification is served even over a row stored public.
    await local.insert("feed_issues", [_issue(3) | IDENTITY])
    await _compose(local, [3])
    current = await store.repository(local, "team", "widgets/repo")
    await store.put_repository(local, current | {"is_private": 1})
    assert [row["is_private"] for row in await local.query_all(VIEW)] == [1, 1, 1]


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_private_mark_writes_the_public_documents_in_batches_of_keys(local, monkeypatch):
    numbers = [1, 2, 3, 4, 5]
    await local.insert("feed_issues", [_issue(n) | IDENTITY for n in numbers])
    await _compose(local, numbers)
    # 2 and 4 are stored private already.
    await _compose(local, [2, 4], private=True)
    before = await local.query_all(VIEW)
    marked = []
    execute = local.execute

    async def recorded(sql, params=None, **kwargs):
        if sql.startswith("INSERT INTO feed_documents") and params:
            marked.append(params["numbers"])
        await execute(sql, params, **kwargs)

    monkeypatch.setattr(local, "execute", recorded)
    monkeypatch.setattr(store, "MARK_BATCH", 2)
    observed = NOW + timedelta(hours=1)
    await store.mark_documents_private(local, "team", "widgets/repo", observed)
    assert marked == [[1, 3], [5]]
    after = await local.query_all(VIEW)
    assert [row["is_private"] for row in after] == [1] * 5
    assert [row["body"] for row in after] == [row["body"] for row in before]
    moved = [new["changed_at"] > old["changed_at"] for old, new in zip(before, after, strict=True)]
    assert moved == [True, False, True, False, True]
    checked = await local.query_all(
        "SELECT number, visibility_checked_at FROM feed_documents FINAL ORDER BY number"
    )
    assert [row["visibility_checked_at"] for row in checked] == [
        (observed if n in (1, 3, 5) else NOW).replace(tzinfo=None) for n in numbers
    ]
    # Nothing is left to mark: the next turn writes no row.
    await store.mark_documents_private(local, "team", "widgets/repo", observed)
    assert marked == [[1, 3], [5]]
