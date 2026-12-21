"""The feed writes one whole document per issue into its record, and the view serves it."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from tests.integration.test_github_feed import feed_record as feed_record

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs(
        "creates ClickHouse users or settings profiles; chDB runs every statement as its one user"
    ),
]

REPO = "widgets/repo"


def _aware(row):
    return {
        key: value.replace(tzinfo=UTC)
        if isinstance(value, datetime) and value.tzinfo is None
        else value
        for key, value in row.items()
    }


async def test_initialize_and_a_sync_write_documents_the_view_serves(feed_record, monkeypatch):
    from clickhouse_connect.driver.exceptions import DatabaseError

    from server.core.lease_writes import FenceUnavailableError, fenced
    from server.tracker.app import github_feed as feed
    from server.tracker.domain import github_feed as domain
    from server.tracker.store import github_feed as store

    f = feed_record
    await feed.initialize(f.record, f.org, f.owner)
    assert (await store.owner(f.record))["schema_version"] == feed.SCHEMA_VERSION == 7
    await f.deployment.execute(
        f"GRANT SELECT ON `{f.database}`.`documents` TO `{f.params['reader']}`"
    )
    await f.readonly.connect()

    now = datetime.now(UTC).replace(microsecond=0)
    stamp = now.isoformat()
    # Past the tracker view's bounds: 32,768 body characters, 64 comments of 2,048.
    body = "whole body " + "b" * 40_000 + " body end"
    issue = dict(
        number=1,
        title="Saved",
        body=body,
        labels=[{"name": "bug"}, {"name": "ui"}],
        user={"login": "author"},
        created_at=stamp,
        updated_at=stamp,
    )
    pull = dict(number=2, title="Change", body="pull body", created_at=stamp, updated_at=stamp)
    replies = [
        dict(
            id=n,
            issue_url=f"https://api.github.com/repos/{REPO}/issues/1",
            body=f"reply-{n:03d} " + "c" * 2_500,
            user={"login": f"user-{n}"},
            created_at=(now + timedelta(seconds=n)).isoformat(),
            updated_at=(now + timedelta(seconds=n)).isoformat(),
        )
        for n in range(1, 71)
    ]
    on_pull = dict(
        id=100,
        issue_url=f"https://api.github.com/repos/{REPO}/issues/2",
        body="said on the pull request",
        created_at=stamp,
        updated_at=stamp,
    )
    review = dict(
        id=200,
        pull_request_url=f"https://api.github.com/repos/{REPO}/pulls/2",
        body="inline review",
        created_at=stamp,
        updated_at=stamp,
    )
    batches = {
        "items": [issue, pull | {"pull_request": {}}],
        "comments": [*replies, on_pull],
        "review_comments": [review],
    }

    async def pages(repo, token, stream, since, **kwargs):
        return feed.provider.Batch(batches[stream], True)

    metadata = AsyncMock(return_value=dict(id=7, full_name=REPO, private=False))
    monkeypatch.setattr(feed.provider, "metadata", metadata)
    monkeypatch.setattr(feed.provider, "pages", pages)
    monkeypatch.setattr(feed.provider, "pull_request", AsyncMock(return_value=pull))
    monkeypatch.setattr(feed.store, "clock", AsyncMock(return_value=now))
    options = dict(org=f.org, owner_uuid=f.owner, repo=REPO, allowed_repos={REPO})
    await feed.configure(
        f.record, **options, token="read-only-fixture", provider_name="github", open_repos=set()
    )
    assert await feed.sync(f.record, **options) == dict(items=2, comments=71, review_comments=1)

    # The stored row, field by field: one issue, no pull request and no comment of one.
    issues, comments = await store.document_sources(f.record, f.org, REPO, [1, 2])
    assert [row["number"] for row in issues] == [1] and len(comments) == 70
    assert {comment["item_number"] for comment in comments} == {1}
    expected = (
        feed.identity(f.org)
        | {"repository": REPO}
        | domain.document_row(
            issues[0],
            comments,
            repo=REPO,
            container_label="Repository",
            private=False,
            observed=now,
            ignored=domain.Filters(),
        )
    )
    stored = await f.record.query_all("SELECT * EXCEPT version FROM feed_documents FINAL")
    assert [_aware(row) for row in stored] == [expected]
    text = expected["body"]
    head = f"#1 Saved\nRepository: {REPO}\nState: open · Labels: bug, ui\nAuthor: author\n"
    assert text.startswith(f"{head}Opened: {now:%Y-%m-%d}\n\n{body}\n\n")
    assert all(reply["body"] in text for reply in replies) and text.count("commented at") == 70
    assert text.index(replies[0]["body"]) < text.index(replies[69]["body"])
    assert "said on the pull request" not in text and "inline review" not in text
    assert expected["comments_omitted"] == 0

    # The view, as the reader's credential reads it.
    view = "SELECT * FROM documents"
    served = [_aware(row) for row in await f.readonly.query_all(view)]
    repository = _aware(await store.repository(f.record, f.org, REPO))
    version = await f.record.query_one("SELECT version FROM feed_documents FINAL")
    assert served == [
        dict(
            item_id=f"{REPO}#1",
            repository=REPO,
            title="Saved",
            body=text,
            link=f"https://github.com/{REPO}/issues/1",
            tags=[f"repository:{REPO}", "bug", "ui", "state:open"],
            created_at=now,
            updated_at=now + timedelta(seconds=70),
            changed_at=version["version"].replace(tzinfo=UTC),
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            is_private=0,
            deleted=0,
            fresh_until=repository["visible_until"],
        )
    ]
    assert repository["visible_until"] == now + timedelta(seconds=feed.VISIBILITY_TTL_S)
    with pytest.raises(DatabaseError, match="ACCESS_DENIED|Not enough privileges"):
        await f.readonly.query_one("SELECT body FROM feed_documents LIMIT 1")

    # A rebuild composes the same text again under a later version.
    report = await feed.documents(f.record, **options, rebuild=True)
    assert report == {
        "repositories": {REPO: {"documents": 1, "rebuild_cursor": None}},
        "schema_version": 7,
    }
    rebuilt = [_aware(row) for row in await f.readonly.query_all(view)]
    assert rebuilt[0]["changed_at"] > served[0]["changed_at"]
    assert rebuilt == [served[0] | {"changed_at": rebuilt[0]["changed_at"]}]
    # The rebuild kept the row's revision: a turn fetched before it still publishes.
    assert (await store.repository(f.record, f.org, REPO))["revision"] == repository["revision"]

    # While another writer holds the record's lease, as a rebuild batch does, a turn is
    # refused before it writes and the next one succeeds.
    async with fenced(feed._key(await store.database_uuid(f.record))):
        with pytest.raises(FenceUnavailableError):
            await feed.sync(f.record, **options)
        with pytest.raises(FenceUnavailableError):
            await feed.documents(f.record, **options, rebuild=True)
    unmoved = [_aware(row) for row in await f.readonly.query_all(view)]
    assert unmoved == rebuilt
    assert await feed.sync(f.record, **options) == dict(items=2, comments=71, review_comments=1)

    # A private observation marks the row, whichever issue the turn wrote.
    later = now + timedelta(minutes=1)
    metadata.return_value = dict(id=7, full_name=REPO, private=True)
    monkeypatch.setattr(feed.store, "clock", AsyncMock(return_value=later))
    batches.update(items=[], comments=[], review_comments=[])
    assert await feed.sync(f.record, **options) == dict(items=0, comments=0, review_comments=0)
    private = [_aware(row) for row in await f.readonly.query_all(view)]
    assert private[0]["is_private"] == 1 and private[0]["changed_at"] > rebuilt[0]["changed_at"]
    assert private[0]["body"] == text
    marked = await f.record.query_one(
        "SELECT is_private, visibility_checked_at FROM feed_documents FINAL"
    )
    assert _aware(marked) == dict(is_private=1, visibility_checked_at=later)

    # Public again, with a replay that returns nothing yet. The issue row was stored
    # public, and a rebuild observes nothing: the reader still reads a private document.
    metadata.return_value = dict(id=7, full_name=REPO, private=False)
    assert await feed.sync(f.record, **options) == dict(items=0, comments=0, review_comments=0)
    issue_row = await f.record.query_one("SELECT is_private FROM feed_issues FINAL")
    assert issue_row == dict(is_private=0)
    await feed.documents(f.record, **options, rebuild=True)
    held = [_aware(row) for row in await f.readonly.query_all(view)]
    assert held[0]["is_private"] == 1 and held[0]["changed_at"] > private[0]["changed_at"]
    assert held[0]["body"] == text
    # The replay returns the issue, and its publication makes the document public.
    batches.update(
        items=[issue, pull | {"pull_request": {}}],
        comments=[*replies, on_pull],
        review_comments=[review],
    )
    assert await feed.sync(f.record, **options) == dict(items=2, comments=71, review_comments=1)
    public = [_aware(row) for row in await f.readonly.query_all(view)]
    assert public[0]["is_private"] == 0 and public[0]["body"] == text


async def test_initialize_upgrades_a_version_4_record_and_filters_apply(feed_record, monkeypatch):
    from clickhouse_connect.driver.exceptions import DatabaseError

    from server.tracker.app import github_feed as feed
    from server.tracker.domain import github_feed as domain
    from server.tracker.store import github_feed as store

    f = feed_record
    tables = "SELECT name FROM system.tables WHERE database = currentDatabase() ORDER BY name"
    now = datetime.now(UTC).replace(microsecond=0)
    stamp = now.isoformat()

    def issue(number, login, labels=()):
        return dict(
            number=number,
            title=f"Issue {number}",
            body=f"body of {number}",
            labels=[{"name": name} for name in labels],
            user={"login": login},
            created_at=stamp,
            updated_at=stamp,
        )

    def reply(ident, number, login, body):
        return dict(
            id=ident,
            issue_url=f"https://api.github.com/repos/{REPO}/issues/{number}",
            body=body,
            user={"login": login},
            created_at=(now + timedelta(seconds=ident)).isoformat(),
            updated_at=(now + timedelta(seconds=ident)).isoformat(),
        )

    batches = {
        "items": [issue(1, "octo", ["spam", "bug"]), issue(2, "release-bot"), issue(3, "octo")],
        "comments": [
            reply(1, 1, "octo", "on the spam issue"),
            reply(2, 3, "release-bot", "automated notice"),
            reply(3, 3, "octo", "a person's reply"),
        ],
        "review_comments": [],
    }

    async def pages(repo, token, stream, since, **kwargs):
        return feed.provider.Batch(batches[stream], True)

    monkeypatch.setattr(
        feed.provider, "metadata", AsyncMock(return_value=dict(id=7, full_name=REPO, private=False))
    )
    monkeypatch.setattr(feed.provider, "pages", pages)
    monkeypatch.setattr(feed.store, "clock", AsyncMock(return_value=now))
    options = dict(org=f.org, owner_uuid=f.owner, repo=REPO, allowed_repos={REPO})
    lists = dict(org=f.org, owner_uuid=f.owner)

    # A record as the build before the ignore lists left it: version 4, no feed_filters.
    statements = store.statements()
    with monkeypatch.context() as before:
        before.setattr(feed, "SCHEMA_VERSION", 4)
        before.setattr(
            store, "statements", lambda: [s for s in statements if " feed_filters " not in s]
        )
        await feed.initialize(f.record, f.org, f.owner)
        await feed.configure(
            f.record, **options, token="read-only-fixture", provider_name="github", open_repos=set()
        )
        assert await feed.sync(f.record, **options) == dict(items=3, comments=3, review_comments=0)
    assert (await store.owner(f.record))["schema_version"] == 4
    assert "feed_filters" not in {row["name"] for row in await f.record.query_all(tables)}
    for view in ("documents", "github_issues"):
        await f.deployment.execute(
            f"GRANT SELECT ON `{f.database}`.`{view}` TO `{f.params['reader']}`"
        )
    await f.readonly.connect()
    served = "SELECT * FROM documents ORDER BY item_id"
    whole = [_aware(row) for row in await f.readonly.query_all(served)]
    assert [(row["deleted"], row["title"]) for row in whole] == [
        (0, "Issue 1"),
        (0, "Issue 2"),
        (0, "Issue 3"),
    ]
    assert "automated notice" in whole[2]["body"]
    tracker = "SELECT * FROM github_issues ORDER BY number"
    # The current build syncs the version-4 record and refuses to list what it cannot hold.
    with pytest.raises(domain.FeedInputError, match="predates ignore lists; rerun init"):
        await feed.ignore(f.record, **lists, add={"label": ["spam"]}, remove={})

    # `init` again creates the table and then writes the marker; no document moves, and
    # every rebuild starts again, so the next sync composes each document once more.
    await feed.initialize(f.record, f.org, f.owner)
    assert (await store.owner(f.record))["schema_version"] == feed.SCHEMA_VERSION == 7
    assert "feed_filters" in {row["name"] for row in await f.record.query_all(tables)}
    assert [_aware(row) for row in await f.readonly.query_all(served)] == whole
    restarted = await feed.documents(f.record, **options)
    assert restarted["repositories"] == {REPO: {"documents": 3, "rebuild_cursor": 0}}
    empty = {"labels": {}, "logins": {}, "comment_logins": {}, "schema_version": 7}
    assert await feed.ignore(f.record, **lists, add={}, remove={}) == empty
    assert await feed.sync(f.record, **options) == dict(items=3, comments=3, review_comments=0)
    assert [row["content_sha256"] for row in await f.readonly.query_all(served)] == [
        row["content_sha256"] for row in whole
    ]

    # The lists, as stored and as reported with the documents each value hides.
    report = await feed.ignore(
        f.record,
        **lists,
        add={"label": ["spam", "stale"], "login": ["release-bot"]},
        remove={},
    )
    assert report == {
        "labels": {"spam": {"documents_hidden": 1}, "stale": {"documents_hidden": 0}},
        "logins": {"release-bot": {"documents_hidden": 1}},
        "comment_logins": {},
        "schema_version": 7,
    }
    stored = await f.record.query_all(
        "SELECT * EXCEPT version FROM feed_filters FINAL ORDER BY kind, value"
    )
    assert stored == [
        feed.identity(f.org) | dict(kind=kind, value=value, deleted=0)
        for kind, value in (("label", "spam"), ("label", "stale"), ("login", "release-bot"))
    ]
    with pytest.raises(DatabaseError, match="ACCESS_DENIED|Not enough privileges"):
        await f.readonly.query_one("SELECT value FROM feed_filters LIMIT 1")
    # The change wrote no document; it left the rebuild cursor at the first issue.
    synced = [_aware(row) for row in await f.readonly.query_all(served)]
    assert [row | {"changed_at": None} for row in synced] == [
        row | {"changed_at": None} for row in whole
    ]
    typed = await f.readonly.query_all(tracker)
    assert len(typed) == 3 and "automated notice" in typed[2]["body"]
    pending = await feed.documents(f.record, **options)
    assert pending["repositories"] == {REPO: {"documents": 3, "rebuild_cursor": 0}}

    # The next sync composes every document again under the lists, with nothing fetched.
    batches.update(items=[], comments=[], review_comments=[])
    assert await feed.sync(f.record, **options) == dict(items=0, comments=0, review_comments=0)
    done = await feed.documents(f.record, **options)
    assert done["repositories"] == {REPO: {"documents": 1, "rebuild_cursor": None}}
    hidden = [_aware(row) for row in await f.readonly.query_all(served)]
    nothing = hashlib.sha256(b"").hexdigest()
    for old, row in zip(synced[:2], hidden[:2], strict=True):
        assert row["changed_at"] > old["changed_at"]
        assert row == old | dict(
            deleted=1,
            title="",
            body="",
            tags=[f"repository:{REPO}", "state:open"],
            content_sha256=nothing,
            changed_at=row["changed_at"],
        )
    text = (
        f"#3 Issue 3\nRepository: {REPO}\nState: open\nAuthor: octo\nOpened: {now:%Y-%m-%d}"
        "\n\nbody of 3\n\n"
        f"octo commented at {(now + timedelta(seconds=3)).strftime('%Y-%m-%dT%H:%M:%SZ')}:\n"
        "a person's reply"
    )
    assert hidden[2] == synced[2] | dict(
        body=text,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        updated_at=now + timedelta(seconds=3),
        changed_at=hidden[2]["changed_at"],
    )
    assert hidden[2]["content_sha256"] != synced[2]["content_sha256"]
    # The tracker's view serves every issue and comment as before.
    assert await f.readonly.query_all(tracker) == typed

    # Off the lists, a rebuild brings each document back as it was.
    report = await feed.ignore(
        f.record, **lists, add={}, remove={"label": ["spam"], "login": ["release-bot"]}
    )
    assert report == {
        "labels": {"stale": {"documents_hidden": 0}},
        "logins": {},
        "comment_logins": {},
        "schema_version": 7,
    }
    rebuilt = await feed.documents(f.record, **options, rebuild=True)
    assert rebuilt["repositories"] == {REPO: {"documents": 3, "rebuild_cursor": None}}
    back = [_aware(row) for row in await f.readonly.query_all(served)]
    assert [row | {"changed_at": None} for row in back] == [
        row | {"changed_at": None} for row in synced
    ]
    assert all(new["changed_at"] > old["changed_at"] for old, new in zip(hidden, back, strict=True))

    # The comment list leaves out a login's comments and keeps the issues it opened.
    report = await feed.ignore(f.record, **lists, add={"comment_login": ["release-bot"]}, remove={})
    assert report["comment_logins"] == {"release-bot": {"comments_hidden": 1}}
    await feed.documents(f.record, **options, rebuild=True)
    commented = [_aware(row) for row in await f.readonly.query_all(served)]
    assert [row["deleted"] for row in commented] == [0, 0, 0]
    assert "Author: release-bot" in commented[1]["body"]
    assert "automated notice" not in commented[2]["body"]
    assert "a person's reply" in commented[2]["body"]
    assert await f.readonly.query_all(tracker) == typed
