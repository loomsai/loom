"""The tracker feed leaves ignored labels and logins out of its documents."""

import argparse
import asyncio
import hashlib
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from server.cli import tracker_feed as cli
from server.tracker.app import github_feed as app
from server.tracker.domain import github_feed as domain
from server.tracker.store import github_feed as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.test_feed_documents import (
    HEAD,
    IDENTITY,
    VIEW,
    _comment,
    _fence,
    _issue,
    _Record,
    needs_clickhouse,
)
from tests.unit.test_feed_documents import local as local
from tests.unit.test_tracker_feed_cli import native_lifetime as native_lifetime

OWNER = "00000000-0000-0000-0000-000000000001"
TARGET = "00000000-0000-0000-0000-000000000002"
NOW = datetime(2025, 1, 2, tzinfo=UTC)
REPO = "widgets/repo"
EMPTY = hashlib.sha256(b"").hexdigest()


def _document(issue, comments=(), *, labels=(), logins=(), comment_logins=()):
    ignored = domain.Filters(frozenset(labels), frozenset(logins), frozenset(comment_logins))
    return domain.document_row(
        issue,
        list(comments),
        repo=REPO,
        container_label="Repository",
        private=False,
        observed=NOW,
        ignored=ignored,
    )


def test_an_issue_with_an_ignored_label_is_marked_deleted():
    issue = _issue(body="Body", labels=[{"name": "bug"}, {"name": "spam"}], user={"login": "octo"})
    reply = _comment(1, NOW + timedelta(minutes=1), "reply")
    kept = _document(issue, [reply], labels=["duplicate"])
    assert kept == _document(issue, [reply]) and kept["deleted"] == 0
    row = _document(issue, [reply], labels=["spam", "duplicate"])
    # The row holds nothing the issue said; its address, its repository and its times stay.
    assert (row["deleted"], row["body"], row["title"], row["labels"]) == (
        1,
        "",
        "",
        ["repository:widgets/repo"],
    )
    assert row["content_sha256"] == EMPTY and row["comments_omitted"] == 0
    assert (row["item_id"], row["number"], row["link"]) == (
        "widgets/repo#1",
        1,
        "https://github.com/widgets/repo/issues/1",
    )
    assert row["updated_at"] == NOW + timedelta(minutes=1)
    # A label matches whole and in its stored case.
    assert _document(issue, labels=["spa", "Spam", "spam "])["deleted"] == 0


def test_an_issue_by_an_ignored_login_is_marked_deleted():
    issue = _issue(body="Body", user={"login": "release-bot"})
    assert _document(issue, logins=["octo"])["deleted"] == 0
    row = _document(issue, logins=["release-bot"])
    assert (row["deleted"], row["body"], row["title"], row["content_sha256"]) == (1, "", "", EMPTY)
    # A login is not a label, and a label is not a login.
    assert _document(issue, labels=["release-bot"])["deleted"] == 0
    labelled = _issue(labels=[{"name": "octo"}], user={"login": "author"})
    assert _document(labelled, logins=["octo"])["deleted"] == 0


def test_a_comment_by_an_ignored_login_is_left_out_and_the_hash_changes():
    issue = _issue(body="Body", user={"login": "author"})
    comments = [
        _comment(1, NOW + timedelta(minutes=1), "a person's reply"),
        _comment(2, NOW + timedelta(minutes=2), "automated notice", author="release-bot"),
        _comment(3, NOW + timedelta(minutes=3), "second reply"),
    ]
    whole = _document(issue, comments)
    row = _document(issue, comments, logins=["release-bot"])
    assert row["deleted"] == 0 and row["title"] == "Saved"
    assert "automated notice" in whole["body"] and "automated notice" not in row["body"]
    assert "release-bot" not in row["body"]
    # The text is the one the issue has without that comment, and no line counts it.
    assert row == _document(issue, [comments[0], comments[2]])
    assert row["comments_omitted"] == 0 and "not included" not in row["body"]
    assert row["content_sha256"] != whole["content_sha256"]
    assert row["content_sha256"] == hashlib.sha256(row["body"].encode()).hexdigest()
    # The latest change is that of the comments the text holds.
    assert whole["updated_at"] == row["updated_at"] == NOW + timedelta(minutes=3)
    assert _document(issue, comments[:2], logins=["release-bot"])["updated_at"] == (
        NOW + timedelta(minutes=1)
    )
    # A comment stored private keeps the document private though the text leaves it out.
    private = [comments[0], comments[1] | {"is_private": 1}]
    assert _document(issue, private, logins=["release-bot"])["is_private"] == 1


def test_a_comment_login_leaves_out_its_comments_and_keeps_the_issues_it_opened():
    by_bot = _issue(body="Automated report", user={"login": "release-bot"})
    comments = [
        _comment(1, NOW + timedelta(minutes=1), "automated notice", author="release-bot"),
        _comment(2, NOW + timedelta(minutes=2), "an answer"),
    ]
    row = _document(by_bot, comments, comment_logins=["release-bot"])
    assert (row["deleted"], row["title"]) == (0, "Saved")
    assert "Author: release-bot" in row["body"] and "Automated report" in row["body"]
    assert "automated notice" not in row["body"] and "an answer" in row["body"]
    assert row == _document(by_bot, comments[1:])
    # The login list still leaves out the issues the login opened, and its comments
    # wherever they are: on another's issue, the two lists compose the same document.
    assert _document(by_bot, comments, logins=["release-bot"])["deleted"] == 1
    other = _issue(body="Body", user={"login": "octo"})
    assert _document(other, comments, logins=["release-bot"]) == _document(
        other, comments, comment_logins=["release-bot"]
    )


def test_a_list_change_names_values_a_stored_row_can_hold():
    changes = domain.filter_changes(
        {"label": ["spam", "spam"], "login": ["bot"]}, {"label": ["stale"], "login": []}
    )
    assert changes == {("label", "spam"): 0, ("login", "bot"): 0, ("label", "stale"): 1}
    assert domain.filter_changes({}, {}) == {}
    # The same text may be on one list and taken off the other.
    assert domain.filter_changes({"label": ["x"]}, {"login": ["x"]}) == {
        ("label", "x"): 0,
        ("login", "x"): 1,
    }
    for add, remove in (
        ({"label": [""]}, {}),
        ({}, {"login": ["u" * 257]}),
    ):
        with pytest.raises(domain.FeedInputError, match="1 to 256 characters"):
            domain.filter_changes(add, remove)
    assert domain.filter_changes({"login": ["u" * 256]}, {}) == {("login", "u" * 256): 0}
    # A comment login is a list of its own, held to the same bounds.
    assert domain.filter_changes({"comment_login": ["bot"]}, {"login": ["bot"]}) == {
        ("comment_login", "bot"): 0,
        ("login", "bot"): 1,
    }
    with pytest.raises(domain.FeedInputError, match="1 to 256 characters"):
        domain.filter_changes({"comment_login": ["u" * 257]}, {})
    with pytest.raises(domain.FeedInputError, match="both added and removed"):
        domain.filter_changes({"label": ["spam"]}, {"label": ["spam"]})


def test_the_filter_table_is_keyed_by_kind_and_value_and_created_before_the_views():
    statements = store.statements()
    (table,) = [s for s in statements if s.startswith("CREATE TABLE IF NOT EXISTS feed_filters ")]
    assert table.endswith("ENGINE = ReplacingMergeTree(version) ORDER BY (org, kind, value)")
    columns = table.split(" (", 1)[1].split(") ENGINE", 1)[0]
    assert columns == (
        "`org` String, `namespace` String, `agent` String, `user_id` String, "
        "`session_id` String, `actor` String, `source_class` String, `kind` String, "
        "`value` String, `deleted` UInt8, version DateTime64(3, 'UTC') DEFAULT now64(3)"
    )
    views = [i for i, s in enumerate(statements) if s.startswith("CREATE VIEW")]
    assert statements.index(table) < min(views)
    assert "feed_filters" in store.TABLES and app._FILTERS_VERSION == 5
    assert app._COMMENT_FILTERS_VERSION == 6 and app.SCHEMA_VERSION == 7


async def test_the_list_reads_filter_on_the_sort_key_and_name_no_body():
    ch = RecordingCH()
    ch.on("FROM feed_filters FINAL", [{"kind": "label", "value": "spam"}])
    ch.on("arrayIntersect", [{"value": "spam", "issues": 3}])
    ch.on("author AS value, count() AS issues", [{"value": "bot", "issues": 2}])
    ch.on("FROM feed_comments FINAL", [{"value": "bot", "comments": 4}])
    ch.on("FROM feed_repositories FINAL", [])
    assert await store.filters(ch, "team") == [{"kind": "label", "value": "spam"}]
    (listed,) = ch.statements("FROM feed_filters FINAL")
    assert "PREWHERE org = {org:String} WHERE deleted = 0" in listed.sql
    assert listed.params == {"org": "team", "limit": store.MAX_FILTERS}
    counts = await store.hidden_counts(ch, "team", ["spam", "stale"], ["bot"])
    assert counts == ({"spam": 3}, {"bot": 2})
    by_label, by_login = ch.statements("FROM feed_issues FINAL")
    for read in (by_label, by_login):
        # Under FINAL the filter that narrows the read names the sort key alone.
        assert "PREWHERE org = {org:String}" in read.sql
        assert "body" not in read.sql and "*" not in read.sql and "title" not in read.sql
    assert by_label.params == {"org": "team", "values": ["spam", "stale"], "limit": 2}
    assert by_login.params == {"org": "team", "values": ["bot"], "limit": 1}
    assert await store.hidden_comment_counts(ch, "team", ["bot", "ghost"]) == {"bot": 4}
    (by_comment,) = ch.statements("FROM feed_comments FINAL")
    # Conversation comments on issues: the sort key in PREWHERE, the author of the merged
    # row, and the issue numbers, which leave out a pull request's comments.
    assert "PREWHERE org = {org:String} AND review = 0" in by_comment.sql
    assert "(repository, item_number) IN (SELECT repository, number FROM feed_issues" in (
        by_comment.sql
    )
    assert "body" not in by_comment.sql and "*" not in by_comment.sql
    assert by_comment.params == {"org": "team", "values": ["bot", "ghost"], "limit": 2}
    # An empty list is not read.
    assert await store.hidden_counts(RecordingCH(), "team", [], []) == ({}, {})
    assert await store.hidden_comment_counts(RecordingCH(), "team", []) == {}
    assert await store.repositories(ch, "team", "widgets/a", 2) == []
    (rows,) = ch.statements("FROM feed_repositories FINAL")
    assert "PREWHERE org = {org:String} AND repository > {after:String}" in rows.sql
    assert rows.params == {"org": "team", "after": "widgets/a", "limit": 2}


# --- a record in memory --------------------------------------------------------------


def _repository(name=REPO, **values):
    return (
        app.identity("team")
        | dict(
            repository=name,
            repository_id=7,
            owner_uuid=OWNER,
            token_enc="sealed-secret",
            is_private=0,
            available=1,
            visible_until=NOW + timedelta(seconds=app.VISIBILITY_TTL_S),
            cursors="{}",
            max_pages=5,
            revision=uuid.uuid4(),
        )
        | values
    )


@pytest.fixture
def memory(monkeypatch):
    """A record of the current version in memory: its repositories, the issues of
    `widgets/repo`, the two lists and the last document written for each issue."""
    state = SimpleNamespace(
        version=app.SCHEMA_VERSION,
        rows={REPO: _repository()},
        issues={},
        comments=[],
        listed={},
        documents={},
        batches=[],
        clock=ManualClock(t=1000.0),
        batch_seconds=0.0,
    )

    async def owner(ch):
        return dict(org="team", owner_uuid=OWNER, schema_version=state.version)

    async def repository(ch, org, repo):
        found = [row for name, row in state.rows.items() if name.lower() == repo.lower()]
        return dict(found[0]) if found else None

    async def repositories(ch, org, after, limit):
        return [dict(state.rows[name]) for name in sorted(state.rows) if name > after][:limit]

    async def put_repository(ch, row):
        state.rows[row["repository"]] = dict(row)

    async def issue_numbers(ch, org, repo, after, limit):
        return sorted(n for n in state.issues if n > after)[:limit]

    async def document_sources(ch, org, repo, numbers):
        issues = [state.issues[n] for n in numbers if n in state.issues]
        return issues, [c for c in state.comments if c["item_number"] in numbers]

    async def put_documents(ch, rows, identity, repo):
        state.batches.append([row["number"] for row in rows])
        state.documents |= {row["number"]: row for row in rows}
        state.clock.advance(state.batch_seconds)

    async def document_count(ch, org, repo):
        return sum(not row["deleted"] for row in state.documents.values())

    async def mark_documents_private(ch, org, repo, observed):
        state.documents = {n: row | {"is_private": 1} for n, row in state.documents.items()}

    async def private_documents(ch, org, repo, numbers):
        return {n for n in numbers if state.documents.get(n, {}).get("is_private")}

    async def filters(ch, org):
        return [
            dict(kind=kind, value=value)
            for (kind, value), deleted in sorted(state.listed.items())
            if not deleted
        ]

    async def put_filters(ch, rows):
        state.listed |= {(row["kind"], row["value"]): row["deleted"] for row in rows}

    async def put_items(ch, table, rows, identity, repo):
        if table == "feed_issues":
            state.issues |= {row["number"]: row for row in rows}

    async def hidden_counts(ch, org, labels, logins):
        issues = state.issues.values()
        return (
            {v: n for v in labels if (n := sum(v in issue["labels"] for issue in issues))},
            {v: n for v in logins if (n := sum(v == issue["author"] for issue in issues))},
        )

    async def hidden_comment_counts(ch, org, logins):
        authors = [comment["author"] for comment in state.comments]
        return {v: n for v in logins if (n := authors.count(v))}

    monkeypatch.setattr(app, "fenced", _fence)
    monkeypatch.setattr(app, "resealed", lambda purpose, token: None)
    monkeypatch.setattr(app, "unseal", lambda purpose, token: "read-only-secret")
    monkeypatch.setattr(app.time, "monotonic", state.clock.monotonic)
    for name, fake in dict(
        owner=owner,
        repository=repository,
        repositories=repositories,
        put_repository=put_repository,
        issue_numbers=issue_numbers,
        document_sources=document_sources,
        put_documents=put_documents,
        document_count=document_count,
        mark_documents_private=mark_documents_private,
        private_documents=private_documents,
        filters=filters,
        put_filters=put_filters,
        put_items=put_items,
        hidden_counts=hidden_counts,
        hidden_comment_counts=hidden_comment_counts,
        database_uuid=AsyncMock(return_value=TARGET),
        provider=AsyncMock(return_value="github"),
        clock=AsyncMock(return_value=NOW),
        item_comments=AsyncMock(return_value=([], False)),
    ).items():
        monkeypatch.setattr(app.store, name, fake)
    monkeypatch.setattr(
        app.provider, "metadata", AsyncMock(return_value=dict(id=7, full_name=REPO, private=False))
    )
    monkeypatch.setattr(app.provider, "pages", AsyncMock(return_value=app.provider.Batch([], True)))
    return state


async def _ignore(ch=None, **lists):
    """`label`, `login`, `comment_login` and each `remove_<kind>`, as the command's
    flags."""
    return await app.ignore(
        ch or object(),
        org="team",
        owner_uuid=OWNER,
        add={kind: lists.get(kind, []) for kind in domain.FILTER_KINDS},
        remove={kind: lists.get(f"remove_{kind}", []) for kind in domain.FILTER_KINDS},
    )


async def _rebuild(ch=None):
    options = dict(org="team", owner_uuid=OWNER, repo=REPO, allowed_repos={REPO})
    return await app.documents(ch or object(), **options, rebuild=True)


async def _sync(ch=None):
    options = dict(org="team", owner_uuid=OWNER, repo=REPO, allowed_repos={REPO})
    return await app.sync(ch or object(), **options)


def _cursors(memory, repo=REPO):
    return json.loads(memory.rows[repo]["cursors"])


def _five_issues():
    """Issues 1 to 5 of one author; 1 and 4 carry the label `spam`."""
    return {
        n: _issue(n, labels=[{"name": "spam"}] if n in (1, 4) else [], user={"login": "octo"})
        for n in range(1, 6)
    }


@pytest.mark.parametrize("after_batch", [1, 3])
async def test_a_filter_added_during_a_rebuild_reaches_every_row(memory, monkeypatch, after_batch):
    """Fails when a row composed before the change survives the rebuild: the change lands
    between two batches, or once the last batch has released the lease."""
    monkeypatch.setattr(app, "DOCUMENT_BATCH", 2)
    memory.issues = _five_issues()
    leases = []

    @asynccontextmanager
    async def fence(name, **kwargs):
        yield lambda uncertain: None
        leases.append(name)
        if len(leases) == after_batch:
            # Rows 1 and 2, or every row, are composed under the empty lists by now.
            assert all(row["deleted"] == 0 for row in memory.documents.values())
            assert 1 in memory.documents
            await _ignore(label=["spam"])

    monkeypatch.setattr(app, "fenced", fence)
    report = await _rebuild()
    hidden = {number: row["deleted"] for number, row in memory.documents.items()}
    if after_batch == 1:
        # The run went back to the first issue and composed every row under the list.
        assert memory.batches == [[1, 2], [1, 2], [3, 4], [5]]
    else:
        # The run was over: the cursor waits at the first issue for the next turn.
        assert memory.batches == [[1, 2], [3, 4], [5]]
        assert report["repositories"][REPO] == {"documents": 5, "rebuild_cursor": 0}
        assert hidden == dict.fromkeys(range(1, 6), 0)
        assert await _sync() == dict(items=0, comments=0, review_comments=0)
        assert memory.batches[3:] == [[1, 2], [3, 4], [5]]
        hidden = {number: row["deleted"] for number, row in memory.documents.items()}
    assert hidden == {1: 1, 2: 0, 3: 0, 4: 1, 5: 0}
    assert memory.documents[1]["body"] == "" and memory.documents[2]["body"] != ""
    assert "documents" not in _cursors(memory)


async def test_a_sync_goes_on_with_an_unfinished_rebuild_until_its_turn_ends(memory, monkeypatch):
    monkeypatch.setattr(app, "DOCUMENT_BATCH", 2)
    memory.issues = _five_issues()
    # With no rebuild cursor a turn composes only what it changed: nothing here.
    await _sync()
    assert memory.batches == []
    await _ignore(login=["octo"])
    stream = {key: value for key, value in _cursors(memory).items() if key != "documents"}
    assert _cursors(memory)["documents"] == 0 and memory.batches == []
    # Each batch takes 70 of the turn's 120 seconds: the third does not start.
    memory.batch_seconds = 70.0
    await _sync()
    assert memory.batches == [[1, 2], [3, 4]] and _cursors(memory) == stream | {"documents": 4}
    assert [memory.documents[n]["deleted"] for n in (1, 2, 3, 4)] == [1, 1, 1, 1]
    # The next turn takes what is left and removes the cursor; the one after has none.
    await _sync()
    assert memory.batches[2:] == [[5]] and _cursors(memory) == stream
    await _sync()
    assert len(memory.batches) == 3


@pytest.mark.parametrize("observer", ["sync", "configure"])
async def test_a_list_change_outlasts_a_private_repository_observed_public(
    memory, monkeypatch, observer
):
    """Fails when the reset of the stream cursors drops the rebuild a list change asked
    for. The replay returns no stored issue, as for issues deleted upstream."""
    monkeypatch.setattr(app, "DOCUMENT_BATCH", 2)
    streams = dict.fromkeys(app.provider.STREAMS, NOW.isoformat())
    memory.rows[REPO] = _repository(is_private=1, cursors=json.dumps(streams))
    memory.issues = {n: issue | {"is_private": 1} for n, issue in _five_issues().items()}
    await _rebuild()
    assert [row["deleted"] for row in memory.documents.values()] == [0] * 5
    await _ignore(label=["spam"])
    assert _cursors(memory) == streams | {"documents": 0}
    # The fixture's provider observes the repository public from here on.
    if observer == "configure":
        monkeypatch.setattr(app, "seal", lambda purpose, token: "sealed-secret")
        monkeypatch.setattr(app.store, "put_provider", AsyncMock())
        await app.configure(
            object(),
            org="team",
            owner_uuid=OWNER,
            repo=REPO,
            token="read-only-secret",
            allowed_repos={REPO},
            provider_name="github",
            open_repos=set(),
        )
        # The stream cursors are reset and the rebuild the change asked for is kept.
        assert _cursors(memory) == {"documents": 0} and memory.rows[REPO]["is_private"] == 0
        report = await app.documents(
            object(), org="team", owner_uuid=OWNER, repo=REPO, allowed_repos={REPO}
        )
        assert report["repositories"][REPO]["rebuild_cursor"] == 0
    del memory.batches[:]
    await _sync()
    assert [call.args[3] for call in app.provider.pages.await_args_list] == [None] * len(streams)
    assert memory.rows[REPO]["is_private"] == 0 and _cursors(memory) == {}
    # The turn went on with the rebuild, so no row keeps what the list hides.
    assert memory.batches == [[1, 2], [3, 4], [5]]
    hidden = {number: row["deleted"] for number, row in memory.documents.items()}
    assert hidden == {1: 1, 2: 0, 3: 0, 4: 1, 5: 0}
    assert memory.documents[1]["body"] == "" and memory.documents[2]["body"] != ""
    # A document stays private until its stored rows carry the public observation.
    assert [row["is_private"] for row in memory.documents.values()] == [1] * 5


def _listed(number, login="octo"):
    """An issue as the API lists it, updated a minute after the one before it."""
    return dict(
        number=number,
        title="Saved",
        body=f"Body {number}",
        user={"login": login},
        created_at=NOW.isoformat(),
        updated_at=(NOW + timedelta(minutes=number)).isoformat(),
    )


async def test_a_rebuild_publishes_no_document_ahead_of_the_replay(memory, monkeypatch):
    """Fails when the turn that observes a repository public again serves the document of
    an issue its replay did not return. The issue rows were stored public before the
    repository went private, so their own classification does not hold a document back."""
    private = False
    returned = [_listed(1), _listed(2), _listed(3, "release-bot")]
    asked = []

    async def metadata(repo, token):
        return dict(id=7, full_name=REPO, private=private)

    async def pages(repo, token, stream, since, *, max_pages):
        asked.append(since)
        # The page budget cuts the scan of the items: it is not complete.
        return app.provider.Batch(returned if stream == "items" else [], stream != "items")

    def documents():
        return {
            number: (row["is_private"], row["deleted"], bool(row["body"]))
            for number, row in sorted(memory.documents.items())
        }

    monkeypatch.setattr(app.provider, "metadata", metadata)
    monkeypatch.setattr(app.provider, "pages", pages)
    await _sync()
    assert documents() == {1: (0, 0, True), 2: (0, 0, True), 3: (0, 0, True)}
    private, returned = True, []
    await _sync()
    assert documents() == {1: (1, 0, True), 2: (1, 0, True), 3: (1, 0, True)}
    # The issue rows keep the classification of the turn that wrote them.
    assert [issue["is_private"] for issue in memory.issues.values()] == [0, 0, 0]
    await _ignore(login=["release-bot"])

    private, returned = False, [_listed(1)]
    del asked[:], memory.batches[:]
    await _sync()
    assert asked == [None] * len(app.provider.STREAMS)
    # The turn published the issue its replay returned, then went on with the rebuild
    # the list change asked for, which published nothing.
    assert memory.batches == [[1], [1, 2, 3]] and set(_cursors(memory)) == {"items"}
    assert documents() == {1: (0, 0, True), 2: (1, 0, True), 3: (1, 1, False)}
    # The command's rebuild makes no request either.
    await _rebuild()
    assert documents() == {1: (0, 0, True), 2: (1, 0, True), 3: (1, 1, False)}
    # A later turn's replay returns the second issue, which publishes its document.
    returned = [_listed(2)]
    await _sync()
    assert documents() == {1: (0, 0, True), 2: (0, 0, True), 3: (1, 1, False)}


async def test_a_rebuild_of_a_private_repository_reads_no_private_documents(memory, monkeypatch):
    """Fails when a batch reads which documents are stored private though the repository's
    stored privacy already writes every row private."""
    held = AsyncMock(return_value={2})
    monkeypatch.setattr(app.store, "private_documents", held)
    memory.issues = _five_issues()
    memory.rows[REPO] = _repository(is_private=1)
    await _rebuild()
    assert [row["is_private"] for row in memory.documents.values()] == [1] * 5
    held.assert_not_awaited()
    # A repository stored public reads them, and the document stored private stays so.
    memory.rows[REPO] = _repository()
    await _rebuild()
    assert [call.args[3] for call in held.await_args_list] == [[1, 2, 3, 4, 5]]
    assert [row["is_private"] for row in memory.documents.values()] == [0, 1, 0, 0, 0]


async def test_a_turn_out_of_time_or_without_a_cursor_starts_no_batch(memory):
    memory.issues = _five_issues()
    spec = app._PROVIDERS["github"]
    arguments = (object(), spec, "team", REPO, OWNER, TARGET)
    # A turn resumes a rebuild; it never begins one.
    await app._rebuild(*arguments, resume_until=memory.clock.t + 60)
    assert memory.batches == [] and "documents" not in _cursors(memory)
    memory.rows[REPO]["cursors"] = json.dumps({"documents": 2})
    await app._rebuild(*arguments, resume_until=memory.clock.t)
    assert memory.batches == [] and _cursors(memory) == {"documents": 2}
    await app._rebuild(*arguments, resume_until=memory.clock.t + 60)
    assert memory.batches == [[3, 4, 5]] and "documents" not in _cursors(memory)


async def test_a_record_that_predates_the_lists_composes_every_issue(memory, monkeypatch):
    memory.version = 4
    memory.issues = _five_issues()
    memory.listed = {("label", "spam"): 0}
    read = AsyncMock()
    monkeypatch.setattr(app.store, "filters", read)
    await _rebuild()
    assert [row["deleted"] for row in memory.documents.values()] == [0] * 5
    with pytest.raises(domain.FeedInputError, match="predates ignore lists; rerun init"):
        await _ignore()
    with pytest.raises(domain.FeedInputError, match="predates ignore lists; rerun init"):
        await _ignore(label=["stale"])
    # The table a version-4 record lacks is never read.
    read.assert_not_awaited()
    assert memory.listed == {("label", "spam"): 0} and "documents" not in _cursors(memory)


async def test_a_record_that_predates_comment_lists_refuses_a_comment_login(memory):
    memory.version = 5
    memory.issues = _five_issues()
    memory.listed = {("login", "bot"): 0}
    for lists in (dict(comment_login=["bot"]), dict(label=["spam"], remove_comment_login=["x"])):
        with pytest.raises(
            domain.FeedInputError, match="predates comment ignore lists; rerun init"
        ):
            await _ignore(**lists)
    assert memory.listed == {("login", "bot"): 0} and "documents" not in _cursors(memory)
    # The other lists still change.
    assert await _ignore(label=["spam"]) == {
        "labels": {"spam": {"documents_hidden": 2}},
        "logins": {"bot": {"documents_hidden": 0}},
        "comment_logins": {},
        "schema_version": 5,
    }


async def test_the_ignore_command_refuses_what_it_cannot_apply(memory, monkeypatch):
    for lists in (dict(label=[""]), dict(label=["a"], remove_label=["a"])):
        with pytest.raises(domain.FeedInputError):
            await _ignore(**lists)
    monkeypatch.setattr(store, "MAX_FILTERS", 3)
    await _ignore(label=["a", "b"], login=["c"])
    before = (dict(memory.listed), dict(memory.rows))
    with pytest.raises(domain.FeedInputError, match="hold at most 3 values"):
        await _ignore(login=["d"])
    assert (memory.listed, memory.rows) == before
    # A value taken off in the same change makes room, and one already listed needs none.
    await _ignore(login=["d", "c"], remove_label=["a"])
    assert await _ignore(label=["b"]) == {
        "labels": {"b": {"documents_hidden": 0}},
        "logins": {"c": {"documents_hidden": 0}, "d": {"documents_hidden": 0}},
        "comment_logins": {},
        "schema_version": 7,
    }
    # The three lists share the bound.
    with pytest.raises(domain.FeedInputError, match="hold at most 3 values"):
        await _ignore(comment_login=["e"])
    memory.version = app.SCHEMA_VERSION + 1
    with pytest.raises(domain.FeedInputError, match="another deployment or schema"):
        await _ignore(label=["e"])


async def test_a_change_cut_before_the_lists_is_a_change_again(memory, monkeypatch):
    memory.issues = _five_issues()
    put_filters = app.store.put_filters
    monkeypatch.setattr(app.store, "put_filters", AsyncMock(side_effect=OSError("unavailable")))
    with pytest.raises(OSError):
        await _ignore(label=["spam"])
    # The cursor moved and the lists did not: the rebuild it asks for changes no row.
    assert _cursors(memory) == {"documents": 0} and memory.listed == {}
    await _rebuild()
    assert [row["deleted"] for row in memory.documents.values()] == [0] * 5
    monkeypatch.setattr(app.store, "put_filters", put_filters)
    await _ignore(label=["spam"])
    assert _cursors(memory) == {"documents": 0} and memory.listed == {("label", "spam"): 0}


def test_the_ignore_command_takes_a_source_and_repeated_list_flags():
    parser = argparse.ArgumentParser()
    cli.register_tracker_feed(parser.add_subparsers())
    common = ["tracker-feed", "ignore", "--org", "team", "--writer-user", "writer"]
    args = parser.parse_args([*common, "--source", "widgets"])
    assert (args.label, args.login, args.remove_label, args.remove_login) == ([], [], [], [])
    assert (args.comment_login, args.remove_comment_login) == ([], [])
    flags = ["--comment-login", "bot", "--comment-login", "ci", "--remove-comment-login", "x"]
    args = parser.parse_args([*common, "--source", "widgets", *flags])
    assert (args.comment_login, args.remove_comment_login) == (["bot", "ci"], ["x"])
    flags = ["--label", "spam", "--login", "bot", "--label", "stale", "--remove-login", "octo"]
    args = parser.parse_args([*common, "--source", "widgets", *flags, "--remove-label", "old"])
    assert (args.label, args.login) == (["spam", "stale"], ["bot"])
    assert (args.remove_label, args.remove_login, args.func) == (["old"], ["octo"], cli._command)
    with pytest.raises(SystemExit):
        parser.parse_args(common)
    with pytest.raises(SystemExit):
        parser.parse_args([*common, "--source", "widgets", "--repo", "widgets/repo"])


async def test_a_comment_login_from_the_command_reaches_the_next_feed_pass(memory, capsys):
    parser = argparse.ArgumentParser()
    cli.register_tracker_feed(parser.add_subparsers())
    with pytest.raises(SystemExit):
        parser.parse_args(["tracker-feed", "ignore", "--help"])
    shown = " ".join(capsys.readouterr().out.split())
    assert "--login LOGIN Ignore issues opened by this login and its comments" in shown
    assert "--comment-login COMMENT_LOGIN Ignore comments by this login and keep" in shown
    memory.issues = {1: _issue(1, body="Automated report", user={"login": "bot-x"})}
    memory.comments = [
        _comment(1, NOW + timedelta(minutes=1), "automated notice", author="bot-x"),
        _comment(2, NOW + timedelta(minutes=2), "an answer"),
    ]
    common = ["tracker-feed", "ignore", "--org", "team", "--writer-user", "writer"]
    args = parser.parse_args([*common, "--source", "feed", "--comment-login", "bot-x"])
    report = await cli._work(args, object(), OWNER, {REPO}, set(), None)
    assert report["comment_logins"] == {"bot-x": {"comments_hidden": 1}}
    assert _cursors(memory) == {"documents": 0}
    await _sync()
    (document,) = memory.documents.values()
    assert document["deleted"] == 0 and "Author: bot-x" in document["body"]
    assert "Automated report" in document["body"] and "an answer" in document["body"]
    assert "automated notice" not in document["body"]


# --- the statements, run on clickhouse-local -----------------------------------------


@pytest.fixture
def on_local(monkeypatch):
    """The feed's own calls over a clickhouse-local record: no lease server, and the
    owner row with its version as the record's client returns it, a number."""
    monkeypatch.setattr(app, "fenced", _fence)
    monkeypatch.setattr(app.store, "database_uuid", AsyncMock(return_value=TARGET))
    current = dict(org="team", owner_uuid=OWNER, schema_version=app.SCHEMA_VERSION)
    monkeypatch.setattr(app.store, "owner", AsyncMock(return_value=current))


async def _versions(ch):
    """The version of every list row, repository row and document. Each write takes a
    later version than its key holds, so equal answers mean nothing was written."""
    return [
        await ch.query_all(f"SELECT {key}, version FROM {table} FINAL ORDER BY {key}")
        for table, key in (
            ("feed_filters", "org, kind, value"),
            ("feed_repositories", "org, repository"),
            ("feed_documents", "org, repository, number"),
        )
    ]


@needs_clickhouse
async def test_removing_a_filter_brings_the_issue_back_after_the_rebuild(local, on_local):
    labelled = _issue(1, body="Body", labels=[{"name": "spam"}], user={"login": "octo"})
    await local.insert("feed_issues", [labelled | IDENTITY, _issue(2, body="Other") | IDENTITY])
    await _rebuild(local)
    first = await local.query_all(VIEW)
    assert [(row["deleted"], row["title"]) for row in first] == [(0, "Saved"), (0, "Saved")]
    head = HEAD.replace("State: open", "State: open · Labels: spam")
    assert first[0]["body"] == head.replace("Author: unknown", "Author: octo") + "\n\nBody"

    assert await _ignore(local, label=["spam"]) == {
        "labels": {"spam": {"documents_hidden": 1}},
        "logins": {},
        "comment_logins": {},
        "schema_version": 7,
    }
    # The change wrote no document: the rows wait for the rebuild its cursor asks for.
    assert await local.query_all(VIEW) == first
    report = await app.documents(
        local, org="team", owner_uuid=OWNER, repo=REPO, allowed_repos={REPO}
    )
    assert report["repositories"] == {REPO: {"documents": 2, "rebuild_cursor": 0}}
    report = await _rebuild(local)
    assert report["repositories"] == {REPO: {"documents": 1, "rebuild_cursor": None}}
    hidden = await local.query_all(VIEW)
    assert hidden[0] | {"changed_at": None} == first[0] | dict(
        deleted=1,
        body="",
        title="",
        tags=["repository:widgets/repo", "state:open"],
        content_sha256=EMPTY,
        changed_at=None,
    )
    assert hidden[0]["changed_at"] > first[0]["changed_at"]
    assert hidden[1] | {"changed_at": None} == first[1] | {"changed_at": None}

    # Off the list, and after the rebuild, the document is the one it was.
    assert (await _ignore(local, remove_label=["spam"]))["labels"] == {}
    await _rebuild(local)
    back = await local.query_all(VIEW)
    assert back[0] | {"changed_at": None} == first[0] | {"changed_at": None}
    assert back[0]["changed_at"] > hidden[0]["changed_at"]
    # A value put back on its list reads as listed: the last write of a key wins.
    assert (await _ignore(local, label=["spam"]))["labels"] == {"spam": {"documents_hidden": 1}}
    stored = await local.query_all(
        "SELECT * EXCEPT version FROM feed_filters FINAL ORDER BY kind, value"
    )
    assert stored == [app.identity("team") | dict(kind="label", value="spam", deleted=0)]


@needs_clickhouse
async def test_the_typed_rows_keep_the_issue(local, on_local):
    by_bot = _issue(1, body="Automated report", user={"login": "release-bot"})
    by_person = _issue(2, body="A question", user={"login": "octo"})
    await local.insert("feed_issues", [by_bot | IDENTITY, by_person | IDENTITY])
    replies = [
        _comment(1, NOW, "on the report", number=1),
        _comment(2, NOW, "automated notice", number=2, author="release-bot"),
        _comment(3, NOW + timedelta(minutes=1), "an answer", number=2),
    ]
    await local.insert("feed_comments", [row | IDENTITY for row in replies])
    typed = (
        "SELECT * FROM feed_issues FINAL ORDER BY number",
        "SELECT * FROM feed_comments FINAL ORDER BY comment_id",
        "SELECT * FROM github_issues ORDER BY number",
    )
    before = [await local.query_all(read) for read in typed]
    assert [len(rows) for rows in before] == [2, 3, 2]
    assert "automated notice" in before[2][1]["body"]

    await _ignore(local, login=["release-bot"])
    await _rebuild(local)
    documents = await local.query_all(VIEW)
    assert [row["deleted"] for row in documents] == [1, 0]
    head = HEAD.replace("#1", "#2").replace("Author: unknown", "Author: octo")
    assert documents[1]["body"] == (
        head + "\n\nA question\n\nocto commented at 2025-01-02T00:01:00Z:\nan answer"
    )
    # The tracker's rows and its view hold every issue and comment, as they were written.
    assert [await local.query_all(read) for read in typed] == before


@needs_clickhouse
async def test_a_comment_login_hides_its_issue_comments_and_keeps_its_issues(local, on_local):
    by_bot = _issue(1, body="Automated report", user={"login": "release-bot"})
    by_person = _issue(2, body="A question", user={"login": "octo"})
    stamp = NOW.isoformat()
    pull = domain.item_row(
        REPO, dict(number=3, title="Change", created_at=stamp, updated_at=stamp), is_pr=True
    )
    await local.insert("feed_issues", [by_bot | IDENTITY, by_person | IDENTITY])
    await local.insert("feed_prs", [pull | IDENTITY])
    replies = [
        _comment(1, NOW, "on the report", number=1),
        _comment(2, NOW, "automated notice", number=2, author="release-bot"),
        _comment(3, NOW + timedelta(minutes=1), "an answer", number=2),
        # In no document: a pull request's conversation and its review comments.
        _comment(4, NOW, "on the pull request", number=3, author="release-bot"),
        _comment(5, NOW, "inline", number=3, author="release-bot") | {"review": 1},
    ]
    # A retracted comment keeps its key and loses its author.
    blank = _comment(6, NOW, "said once", number=2, author="release-bot") | IDENTITY
    stored = [row | IDENTITY | {"version": NOW} for row in (*replies, blank)]
    await local.insert("feed_comments", stored)
    later = NOW + timedelta(hours=1)
    await local.insert("feed_comments", [blank | {"body": "", "author": "", "version": later}])
    # Another organization's comment by the same login.
    await local.insert("feed_comments", [replies[1] | IDENTITY | {"org": "another"}])

    report = await _ignore(local, comment_login=["release-bot", "ghost"])
    assert report["comment_logins"] == {
        "ghost": {"comments_hidden": 0},
        "release-bot": {"comments_hidden": 1},
    }
    assert (report["logins"], report["schema_version"]) == ({}, 7)
    await _rebuild(local)
    documents = await local.query_all(VIEW)
    assert [row["deleted"] for row in documents] == [0, 0]
    assert "Author: release-bot" in documents[0]["body"]
    assert "Automated report" in documents[0]["body"]
    assert "automated notice" not in documents[1]["body"]
    assert "an answer" in documents[1]["body"]
    # Off the list, and after the rebuild, the comment is back.
    assert (await _ignore(local, remove_comment_login=["release-bot"]))["comment_logins"] == {
        "ghost": {"comments_hidden": 0}
    }
    await _rebuild(local)
    assert "automated notice" in (await local.query_all(VIEW))[1]["body"]


@needs_clickhouse
async def test_a_list_change_clears_every_repositorys_documents_cursor(
    local, on_local, monkeypatch
):
    monkeypatch.setattr(app, "REPOSITORY_BATCH", 2)
    current = await store.repository(local, "team", REPO)
    streams = {"comments": NOW.isoformat(), "items": NOW.isoformat()}
    # One repository in the middle of a rebuild, one hidden, one of another organization.
    others = [
        current
        | dict(repository="widgets/alpha", cursors=json.dumps(streams | {"documents": 1500})),
        current | dict(repository="widgets/zeta", available=0, cursors=json.dumps(streams)),
        current | dict(repository="widgets/other", org="another"),
    ]
    for row in others:
        await store.put_repository(local, row | {"revision": uuid.uuid4()})
    read = (
        "SELECT * EXCEPT (version, cursors) FROM feed_repositories FINAL ORDER BY org, repository"
    )
    before = await local.query_all(read)

    await _ignore(local, login=["release-bot"])
    cursors = {
        (row["org"], row["repository"]): json.loads(row["cursors"])
        for row in await local.query_all(
            "SELECT org, repository, cursors FROM feed_repositories FINAL"
        )
    }
    assert cursors == {
        ("team", "widgets/alpha"): streams | {"documents": 0},
        ("team", REPO): {"documents": 0},
        ("team", "widgets/zeta"): streams | {"documents": 0},
        ("another", "widgets/other"): {},
    }
    # Nothing else of a row moved: its revision, its credential and its visibility stay.
    assert await local.query_all(read) == before
    written = await _versions(local)
    assert [len(rows) for rows in written] == [1, 4, 0]

    # A value already on its list is no change: no list row and no cursor is written.
    await _ignore(local, login=["release-bot"], remove_label=["never-listed"])
    assert await _versions(local) == written
    # Taking it off is one, and writes every repository of the organization again.
    await _ignore(local, remove_login=["release-bot"])
    lists, repositories, _documents = await _versions(local)
    assert lists[0]["version"] > written[0][0]["version"]
    moved = {
        row["repository"]: row["version"] > old["version"]
        for row, old in zip(repositories, written[1], strict=True)
    }
    assert moved == {
        "widgets/other": False,
        "widgets/alpha": True,
        REPO: True,
        "widgets/zeta": True,
    }


@needs_clickhouse
async def test_a_rebuild_writes_a_document_stored_private_as_private(local, on_local):
    """Fails when a rebuild, which observes nothing, publishes a document that a private
    observation marked: the issue rows are stored public and the repository is public."""
    labelled = _issue(2, body="Body", labels=[{"name": "spam"}])
    await local.insert("feed_issues", [_issue(1, body="Body") | IDENTITY, labelled | IDENTITY])
    await _rebuild(local)
    stored = (
        "SELECT toUInt32(number) AS number, is_private, deleted, body != '' AS text "
        "FROM feed_documents FINAL ORDER BY number"
    )
    assert await local.query_all(stored) == [
        dict(number=1, is_private=0, deleted=0, text=1),
        dict(number=2, is_private=0, deleted=0, text=1),
    ]
    await store.mark_documents_private(local, "team", REPO, NOW + timedelta(hours=1))
    assert await store.private_documents(local, "team", REPO, [1, 2, 3]) == {1, 2}
    # An issue with no document yet, and a list change that waits for its rebuild.
    await local.insert("feed_issues", [_issue(3, body="Body") | IDENTITY])
    await _ignore(local, label=["spam"])
    before = await local.query_all(VIEW)
    await _rebuild(local)
    # The list reached the marked rows, and neither became public. The first document
    # of an issue takes the classification of its stored rows.
    assert await local.query_all(stored) == [
        dict(number=1, is_private=1, deleted=0, text=1),
        dict(number=2, is_private=1, deleted=1, text=0),
        dict(number=3, is_private=0, deleted=0, text=1),
    ]
    after = await local.query_all(VIEW)
    assert [row["is_private"] for row in after] == [1, 1, 0]
    moved = [new["changed_at"] > old["changed_at"] for old, new in zip(before, after, strict=False)]
    assert moved == [True, True]
    # A publication composes under its turn's observation, and publishes.
    await app._compose(
        local,
        app._PROVIDERS["github"],
        IDENTITY,
        [1],
        private=False,
        observed=NOW + timedelta(hours=2),
        ignored=domain.Filters(),
    )
    assert await store.private_documents(local, "team", REPO, [1, 2, 3]) == {2}
    assert [row["is_private"] for row in await local.query_all(VIEW)] == [0, 1, 0]


@needs_clickhouse
def test_no_flag_prints_both_lists_with_their_counts(
    tmp_path, monkeypatch, capsys, native_lifetime
):
    from server.cli import _ch
    from server.core import ch, pg, pg_profile
    from server.tracker.app import registry_sources

    record = _Record(tmp_path, *store.statements())
    record.disconnect = AsyncMock()

    async def seeded():
        await record.insert("feed_owner", [app._owner_row("team", OWNER)])
        await store.put_repository(record, _repository())
        authors = {1: "octo", 2: "release-bot", 3: "release-bot", 4: "octo"}
        labels = {1: ["spam"], 2: ["spam", "wontfix"], 3: [], 4: ["bug"]}
        await record.insert(
            "feed_issues",
            [
                _issue(n, labels=[{"name": name} for name in labels[n]], user={"login": authors[n]})
                | IDENTITY
                for n in authors
            ],
        )
        # Another organization's issue in the same table is not counted.
        await record.insert(
            "feed_issues", [_issue(9, labels=[{"name": "spam"}]) | IDENTITY | {"org": "another"}]
        )
        await _ignore(record, label=["spam", "wontfix", "stale"], login=["release-bot", "ghost"])
        await _ignore(record, remove_label=["stale"])
        return await _versions(record)

    monkeypatch.setattr(app, "fenced", _fence)
    monkeypatch.setattr(store, "database_uuid", AsyncMock(return_value=OWNER))
    # The owner row with its version as the record's client returns it, a number.
    current = dict(org="team", owner_uuid=OWNER, schema_version=app.SCHEMA_VERSION)
    monkeypatch.setattr(store, "owner", AsyncMock(return_value=current))
    before = asyncio.run(seeded())
    # Five values were written, one of them taken off again, and the repository's cursor.
    assert [len(rows) for rows in before] == [5, 1, 0]

    deployment = SimpleNamespace(connected=False, connect=AsyncMock(), disconnect=AsyncMock())
    endpoint = SimpleNamespace(host="record.example", database="record", port=8443, secure=True)
    monkeypatch.setattr(registry_sources, "refresh_db_sources", AsyncMock(return_value=[]))
    monkeypatch.setattr(ch, "get_client", lambda: deployment)
    monkeypatch.setattr(pg_profile, "check_configured", AsyncMock())
    monkeypatch.setattr(_ch, "check_orgs", AsyncMock())
    monkeypatch.setattr(pg, "close_pool", AsyncMock())
    registered = Mock(return_value=(endpoint, {REPO}, set(), "reader"))
    monkeypatch.setattr(cli, "_registered", registered)
    monkeypatch.setattr(cli, "_connection", AsyncMock(return_value=record))

    parser = argparse.ArgumentParser()
    cli.register_tracker_feed(parser.add_subparsers(dest="command"))
    args = parser.parse_args(
        ["tracker-feed", "ignore", "--org", "team", "--writer-user", "writer", "--source", "feed"]
    )
    assert args.func(args) == 0
    registered.assert_called_once_with(args)
    assert json.loads(capsys.readouterr().out) == {
        "labels": {"spam": {"documents_hidden": 2}, "wontfix": {"documents_hidden": 1}},
        "logins": {"ghost": {"documents_hidden": 0}, "release-bot": {"documents_hidden": 2}},
        "comment_logins": {},
        "schema_version": 7,
    }
    # Reading the lists wrote nothing: no list row and no cursor.
    assert asyncio.run(_versions(record)) == before
    record.disconnect.assert_awaited_once()
