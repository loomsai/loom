"""Feed publication timestamps keep late comments in incremental tracker reads."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

from server.tracker.app import github_feed as app
from server.tracker.domain import github_feed as domain
from server.tracker.domain import linear_feed as linear_domain
from server.tracker.domain.item_ids import item_id
from server.tracker.domain.namespaces import TrackerNamespace
from server.tracker.domain.scope import scope_sql
from server.tracker.store import github_feed as store
from server.tracker.store.source.embed import EmbedReads
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _record():
    return [
        "USE loom",
        *store.statements(),
        "INSERT INTO feed_owner (org, owner_uuid) "
        "VALUES ('team', '00000000-0000-0000-0000-000000000001')",
        "INSERT INTO feed_repositories "
        "(org, repository, owner_uuid, available, visible_until) "
        "VALUES ('team', 'widgets/repo', '00000000-0000-0000-0000-000000000001', "
        "1, '2100-01-01 00:00:00')",
    ]


def _standard(repo):
    """A standard namespace reading `repo`."""
    return TrackerNamespace(org="team", namespace="feed", repos=(repo,))


def _read(setup, sql, params=None):
    rows = run(setup, sql, params)
    for row in rows:
        for column in ("created_at", "updated_at", "closed_at"):
            if isinstance(row.get(column), str):
                row[column] = datetime.fromisoformat(row[column])
    return rows


@pytest.mark.parametrize("view,raw", [("github_issues", "feed_issues"), ("github_prs", "feed_prs")])
@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.asyncio
async def test_late_comment_publication_advances_the_saved_tracker_cursor(view, raw, edit):
    setup = [
        *_record(),
        f"INSERT INTO {raw} "
        "(org, repository, number, source_id, body, updated_at, version) "
        "VALUES ('team', 'widgets/repo', 1, 'widgets/repo#1', 'Item body', "
        "'2000-01-01 00:00:00', '2025-01-02 00:00:00.001')",
        f"CREATE TABLE saved_cursor ENGINE = Memory AS SELECT updated_at, source_id FROM {view}",
        "INSERT INTO feed_comments "
        "(org, repository, comment_id, item_number, body, updated_at, version) "
        "VALUES ('team', 'widgets/repo', 1, 1, 'Late reply', "
        "'1999-01-01 00:00:00', '2025-01-02 00:00:00.002')",
    ]
    if edit:
        setup += [
            "TRUNCATE TABLE saved_cursor",
            f"INSERT INTO saved_cursor SELECT updated_at, source_id FROM {view}",
            "INSERT INTO feed_comments "
            "(org, repository, comment_id, item_number, body, updated_at, version) "
            "VALUES ('team', 'widgets/repo', 1, 1, 'Edited reply', "
            "'1999-01-01 00:00:01', '2025-01-02 00:00:00.003')",
        ]
    rows = run(
        setup,
        f"SELECT body, toString(updated_at) AS published FROM {view} "
        "WHERE (updated_at, source_id) > (SELECT updated_at, source_id FROM saved_cursor)",
    )
    assert rows == [
        {
            "body": "Item body\n" + ("Edited reply" if edit else "Late reply"),
            "published": "2025-01-02 00:00:00.00" + ("3" if edit else "2"),
        }
    ]

    class Source(EmbedReads):
        def __init__(self):
            self.db = "loom"

        def repos(self):
            return ["widgets/repo"]

        def _item_scope(self, alias=""):
            return "is_private = 0 AND "

        async def _rows(self, name, sql, params, **kwargs):
            return _read(setup, sql, params)

    source = Source()
    cursor = datetime(2025, 1, 2, microsecond=2000 if edit else 1000, tzinfo=UTC)
    published = cursor.replace(microsecond=3000 if edit else 2000)
    kind = "issue" if view == "github_issues" else "pr"
    for since_id in (None, "widgets/repo#1"):
        options = dict(kind=kind, closed_days=365, body_chars=600, since_id=since_id)
        changed = await source.embed_items("team", "feed", since=cursor, **options)
        assert len(changed) == 1 and changed[0]["body"] == rows[0]["body"]
        assert changed[0]["updated_at"] == published.replace(tzinfo=None)
        assert await source.embed_items("team", "feed", since=published, **options) == []


def test_millisecond_reader_resumes_after_two_thousand_rows_from_one_publication():
    setup = [
        *_record(),
        "INSERT INTO feed_issues "
        "(org, repository, number, source_id, updated_at, version) "
        "SELECT 'team', 'widgets/repo', number + 1, "
        "concat('widgets/repo#', toString(number + 1)), "
        "toDateTime64('2000-01-01 00:00:00', 3), "
        "toDateTime64('2025-01-02 00:00:00.123456', 6) FROM numbers(2001)",
    ]
    select = "SELECT source_id, updated_at FROM github_issues "
    order = " ORDER BY updated_at, source_id LIMIT 2000"
    first = _read(setup, select + order)
    assert len(first) == 2000
    cursor = first[-1]
    second = _read(
        setup,
        select + "WHERE (updated_at, source_id) > ({since:DateTime64(3)}, {id:String})" + order,
        {"since": cursor["updated_at"], "id": cursor["source_id"]},
    )
    assert len(second) == 1
    assert second[0]["source_id"] not in {row["source_id"] for row in first}
    assert cursor["updated_at"] == datetime(2025, 1, 2, microsecond=123000)


def _insert_recorded(table, row):
    def value(item):
        if isinstance(item, datetime):
            return item.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
        return str(item)

    columns = ", ".join(row)
    data = json.dumps(row, default=value)
    return f"INSERT INTO {table} ({columns}) SELECT {columns} FROM format(JSONEachRow, $${data}$$)"


@pytest.mark.asyncio
@pytest.mark.parametrize("view,raw", [("github_issues", "feed_issues"), ("github_prs", "feed_prs")])
@pytest.mark.parametrize("publication", ["item", "comment"])
@pytest.mark.parametrize("metadata_private,published_private", [(0, 1), (0, 0), (1, 0), (1, 1)])
async def test_contract_reader_keeps_publication_privacy_when_repository_metadata_lags(
    monkeypatch, view, raw, publication, metadata_private, published_private
):
    owner = "00000000-0000-0000-0000-000000000001"
    now = datetime(2025, 1, 2, tzinfo=UTC)
    current = app.identity("team") | dict(
        repository="widgets/repo",
        repository_id=7,
        owner_uuid=uuid.UUID(owner),
        token_enc="",
        is_private=metadata_private,
        available=1,
        visible_until=datetime(2100, 1, 1, tzinfo=UTC),
        cursors="{}",
        max_pages=2,
        revision=uuid.UUID(int=3),
    )
    ch = (
        RecordingCH()
        .on("FROM feed_owner", [{"org": "team", "owner_uuid": owner, "schema_version": 1}])
        .on("AS now_ms", [{"now_ms": int(now.timestamp()) * 1000, "prior_ms": 0}])
        .on("FROM feed_repositories", [current])
    )

    @asynccontextmanager
    async def fence(*args, **kwargs):
        yield lambda uncertain: None

    monkeypatch.setattr(app, "fenced", fence)
    monkeypatch.setattr(app, "resealed", lambda *args: None)
    item = domain.item_row(
        "widgets/repo",
        dict(number=1, body="Item body", created_at=now.isoformat(), updated_at=now.isoformat()),
        is_pr=view == "github_prs",
    )
    comment = domain.comment_row(
        "widgets/repo",
        dict(
            id=1,
            issue_url="https://api.github.com/repos/widgets/repo/issues/1",
            pull_request_url="https://api.github.com/repos/widgets/repo/pulls/1",
            body="New reply",
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        ),
        review=view == "github_prs",
    )
    table = raw if publication == "item" else "feed_comments"
    stream = (
        "items"
        if publication == "item"
        else ("review_comments" if view == "github_prs" else "comments")
    )
    assert await app._publish(
        ch,
        app._PROVIDERS["github"],
        current,
        owner,
        "00000000-0000-0000-0000-000000000002",
        stream,
        domain.Scan(1, {table: [item if publication == "item" else comment]}, [], now.isoformat()),
        app._Observation(7, bool(published_private), now, ""),
    )
    # One replica has learned the raw publication but still holds the previous
    # unexpired repository part. Keep actual writer rows and omit its metadata writes.
    setup = [*_record()[:-1], _insert_recorded("feed_repositories", current)]
    if publication == "comment":
        setup.append(
            _insert_recorded(raw, item | app.identity("team") | {"repository": "widgets/repo"})
        )
    setup.extend(_insert_recorded(table, row) for row in ch.inserted(table))
    ordinary = scope_sql(_standard("widgets/repo"), view)
    rows = run(
        setup,
        f"SELECT 'ordinary' AS reach, body, is_private, toString(id) AS id FROM {view} FINAL "
        f"WHERE {ordinary.sql} UNION ALL "
        f"SELECT 'restricted' AS reach, body, is_private, toString(id) AS id FROM {view} FINAL",
        ordinary.params,
    )
    body = "Item body\n" + ("New reply" if publication == "comment" else "")
    effective_private = int(bool(metadata_private or published_private))
    # one id whatever the visibility: a private repository's row is the public row's item
    family = "issue" if view == "github_issues" else "change"
    expected = {
        "body": body,
        "is_private": effective_private,
        "id": str(item_id(family, "widgets/repo#1")),
    }
    assert [row for row in rows if row["reach"] == "ordinary"] == (
        [] if effective_private else [{"reach": "ordinary", **expected}]
    )
    assert [row for row in rows if row["reach"] == "restricted"] == [
        {"reach": "restricted", **expected}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["hide", "configure", "cursor"])
async def test_repository_controls_replace_future_versions_in_the_record(change):
    clock_row = run([], "SELECT toUnixTimestamp64Milli(now64(3)) AS ms")[0]
    prior = domain.EPOCH + timedelta(days=1, milliseconds=int(clock_row["ms"]))
    current = app.identity("team") | dict(
        repository="widgets/repo",
        repository_id=7,
        owner_uuid=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        token_enc="old-sealed",
        is_private=0,
        available=1,
        visible_until=prior,
        cursors="{}",
        max_pages=2,
        revision=uuid.UUID(int=3),
        version=prior,
    )
    setup = [
        *_record(),
        _insert_recorded("feed_repositories", current),
        "INSERT INTO feed_issues (org, repository, number, source_id, body) "
        "VALUES ('team', 'widgets/repo', 1, 'widgets/repo#1', 'Public item')",
    ]
    changes = {
        "hide": {"available": 0, "visible_until": domain.EPOCH},
        "configure": {"token_enc": "rotated-sealed", "max_pages": 7},
        "cursor": {"cursors": json.dumps({"items": "2025-01-02T00:00:00+00:00"})},
    }[change]
    ch = RecordingCH().on("AS now_ms", lambda sql, params: run(setup, sql, params))
    await store.put_repository(ch, current | changes | {"revision": uuid.UUID(int=4)})
    written = ch.inserted("feed_repositories")[0]
    assert written["version"] == prior + timedelta(milliseconds=1)
    rows = run(
        [*setup, _insert_recorded("feed_repositories", written)],
        "SELECT available, token_enc, cursors, max_pages, "
        "toUnixTimestamp64Milli(visible_until) AS visible_ms, "
        "toUnixTimestamp64Milli(version) AS version_ms, "
        "(SELECT count() FROM github_issues) AS visible_items "
        "FROM feed_repositories FINAL WHERE org = 'team' AND repository = 'widgets/repo'",
    )
    assert len(rows) == 1
    for column in ("available", "token_enc", "cursors"):
        assert rows[0][column] == written[column]
    assert int(rows[0]["max_pages"]) == written["max_pages"]
    expected_visible_ms = (
        int(written["visible_until"].timestamp()) * 1000
        + written["visible_until"].microsecond // 1000
    )
    prior_ms = int(prior.timestamp()) * 1000 + prior.microsecond // 1000
    assert int(rows[0]["visible_ms"]) == expected_visible_ms
    assert int(rows[0]["version_ms"]) == prior_ms + 1
    assert int(rows[0]["visible_items"]) == (0 if change == "hide" else 1)


def _published(repo, number, *, node_id="", private=0):
    """A fed issue row of `repo` as the writer stores it."""
    data = dict(
        number=number,
        node_id=node_id,
        body="Item body",
        created_at="2025-01-02T00:00:00+00:00",
        updated_at="2025-01-02T00:00:00+00:00",
    )
    row = domain.item_row(repo, data, is_pr=False)
    return row | app.identity("team") | {"repository": repo, "is_private": private}


def _repository(repo, *, private=0):
    return (
        "INSERT INTO feed_repositories "
        "(org, repository, owner_uuid, is_private, available, visible_until) "
        f"VALUES ('team', '{repo}', '00000000-0000-0000-0000-000000000001', "
        f"{private}, 1, '2100-01-01 00:00:00')"
    )


@pytest.mark.parametrize("private", [0, 1])
def test_a_transferred_item_keeps_its_id_through_the_view(private):
    """An item transferred to another repository, private or not, keeps its node id, so the
    view gives its new row the id of its old one."""
    setup = [
        *_record(),
        _repository("widgets/other", private=private),
        _insert_recorded("feed_issues", _published("widgets/repo", 1, node_id="I_kwAB1")),
        _insert_recorded(
            "feed_issues", _published("widgets/other", 3, node_id="I_kwAB1", private=private)
        ),
    ]
    rows = run(setup, "SELECT source_id, toString(id) AS id FROM github_issues ORDER BY source_id")
    assert rows == [
        {"source_id": "widgets/other#3", "id": str(item_id("issue", "I_kwAB1"))},
        {"source_id": "widgets/repo#1", "id": str(item_id("issue", "I_kwAB1"))},
    ]


def test_init_upgrades_a_record_written_before_upstream_ids():
    """`init` on an older record adds `upstream_id` to its item tables and replaces its
    views; a row written before reads `''` and keeps the `source_id` form until its next
    fetch, and a row written after follows its node id."""
    older = {
        table: {
            name: kind for name, kind in store.item_columns(view).items() if name != "upstream_id"
        }
        for view, table in (("github_issues", "feed_issues"), ("github_prs", "feed_prs"))
    }
    before = _published("widgets/repo", 1)
    before.pop("upstream_id")
    setup = [
        "USE loom",
        # the owner table `init` claims first
        store.statements()[0],
        store.create_table("feed_issues", older["feed_issues"], "org, repository, number"),
        store.create_table("feed_prs", older["feed_prs"], "org, repository, number"),
        "CREATE VIEW github_issues AS SELECT 1 AS id",
        _insert_recorded("feed_issues", before),
        *store.statements()[1:],
        "INSERT INTO feed_owner (org, owner_uuid) "
        "VALUES ('team', '00000000-0000-0000-0000-000000000001')",
        _repository("widgets/repo"),
        _insert_recorded("feed_issues", _published("widgets/repo", 2, node_id="I_kwAB2")),
    ]
    rows = run(
        setup,
        "SELECT source_id, upstream_id, toString(id) AS id FROM github_issues ORDER BY source_id",
    )
    assert rows == [
        {
            "source_id": "widgets/repo#1",
            "upstream_id": "",
            "id": str(item_id("issue", "widgets/repo#1")),
        },
        {
            "source_id": "widgets/repo#2",
            "upstream_id": "I_kwAB2",
            "id": str(item_id("issue", "I_kwAB2")),
        },
    ]


def test_linear_rows_read_through_the_issue_view_as_private_issues():
    team = "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
    issue = linear_domain.item_row(
        "acme/ENG",
        dict(
            number=7.0,
            title="Retention decision",
            description="Issue body",
            priority=1,
            createdAt="2025-01-02T00:00:00.000Z",
            updatedAt="2025-01-02T00:00:05.000Z",
            completedAt="2025-01-02T00:00:04.000Z",
            state={"type": "completed"},
            labels={"nodes": [{"name": "bug"}]},
            team={"id": team},
        ),
        team,
    )
    comment = linear_domain.comment_row(
        dict(
            id="3a2b1c0d-1111-4222-8333-444455556666",
            body="Linear reply",
            createdAt="2025-01-02T00:00:06.000Z",
            updatedAt="2025-01-02T00:00:06.000Z",
            issue={"number": 7, "team": {"id": team}},
        ),
        team,
    )
    identity = app.identity("team", "process:tracker-linear-feed") | {"repository": "acme/ENG"}
    setup = [
        *_record()[:-1],
        "INSERT INTO feed_repositories "
        "(org, repository, owner_uuid, is_private, available, visible_until) "
        "VALUES ('team', 'acme/ENG', '00000000-0000-0000-0000-000000000001', "
        "1, 1, '2100-01-01 00:00:00')",
        _insert_recorded("feed_providers", identity | {"provider": "linear"}),
        _insert_recorded("feed_issues", issue | identity | {"is_private": 1}),
        _insert_recorded("feed_comments", comment | identity | {"is_private": 1}),
    ]
    select = (
        "SELECT body, is_private, toString(id) AS id, url, severity_level, state_reason, "
        "labels, toString(closed_at) AS closed FROM github_issues FINAL "
    )
    rows = run(setup, select + "WHERE splitByChar('#', source_id)[1] IN ('acme/ENG')")
    assert rows == [
        {
            "body": "Issue body\nLinear reply",
            "is_private": 1,
            "id": str(item_id("issue", "acme/ENG#7")),
            "url": "https://linear.app/acme/issue/ENG-7",
            "severity_level": "critical",
            "state_reason": "completed",
            "labels": ["bug"],
            "closed": "2025-01-02 00:00:04.000",
        }
    ]
    ordinary = scope_sql(_standard("acme/ENG"), "github_issues")
    assert run(setup, select + f"WHERE {ordinary.sql}", ordinary.params) == []

    class Restricted(EmbedReads):
        def __init__(self):
            self.db = "loom"

        def repos(self):
            return ["acme/ENG"]

        def _item_scope(self, alias=""):
            return ""

        async def _rows(self, name, sql, params, **kwargs):
            return _read(setup, sql, params)

    # A duplicate check's candidate carries the record's own link.
    (found,) = asyncio.run(
        Restricted().embed_items_by_number("team", "eng", kind="issue", numbers=[7], body_chars=600)
    )
    assert found["url"] == "https://linear.app/acme/issue/ENG-7"


def test_a_trashed_linear_issue_and_its_comments_stop_serving_their_text():
    team = "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
    said = dict(
        number=7.0,
        title="Retention decision",
        description="Issue body",
        createdAt="2025-01-02T00:00:00.000Z",
        updatedAt="2025-01-02T00:00:05.000Z",
        state={"type": "started"},
        team={"id": team},
    )
    comment = dict(
        id="3a2b1c0d-1111-4222-8333-444455556666",
        body="Linear reply",
        createdAt="2025-01-02T00:00:06.000Z",
        updatedAt="2025-01-02T00:00:06.000Z",
        issue={"number": 7, "team": {"id": team}},
    )
    identity = app.identity("team", "process:tracker-linear-feed") | {"repository": "acme/ENG"}
    later = {"version": "2100-01-01 00:00:00.000"}
    copied = linear_domain.comment_row(comment, team)
    setup = [
        *_record()[:-1],
        "INSERT INTO feed_repositories "
        "(org, repository, owner_uuid, is_private, available, visible_until) "
        "VALUES ('team', 'acme/ENG', '00000000-0000-0000-0000-000000000001', "
        "1, 1, '2100-01-01 00:00:00')",
        _insert_recorded("feed_providers", identity | {"provider": "linear"}),
        _insert_recorded(
            "feed_issues",
            linear_domain.item_row("acme/ENG", said, team) | identity | {"is_private": 1},
        ),
        _insert_recorded("feed_comments", copied | identity | {"is_private": 1}),
        # The trash: the issue's row and its stored comment again, without their text.
        _insert_recorded(
            "feed_issues",
            linear_domain.item_row("acme/ENG", said | {"trashed": True}, team)
            | identity
            | {"is_private": 1}
            | later,
        ),
        _insert_recorded(
            "feed_comments",
            copied | {"body": "", "author": ""} | identity | {"is_private": 1} | later,
        ),
    ]
    rows = run(setup, "SELECT title, body, number FROM github_issues FINAL")
    assert rows == [{"title": "", "body": "\n", "number": 7}]


def test_a_rewritten_comment_is_not_read_again_for_rewriting(monkeypatch):
    team = "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
    identity = app.identity("team", "process:tracker-linear-feed") | {"repository": "acme/ENG"}
    copied = linear_domain.comment_row(
        dict(
            id="3a2b1c0d-1111-4222-8333-444455556666",
            body="Linear reply",
            user={"displayName": "Ada"},
            createdAt="2025-01-02T00:00:06.000Z",
            updatedAt="2025-01-02T00:00:06.000Z",
            issue={"number": 7, "team": {"id": team}},
        ),
        team,
    )
    base = [*_record()[:-1], _insert_recorded("feed_comments", copied | identity)]

    class Reads:
        def __init__(self, setup):
            self.setup = setup

        async def query_all(self, sql, params=None, **kwargs):
            return _read(self.setup, sql, params)

    found, more = asyncio.run(store.item_comments(Reads(base), "team", "acme/ENG", [7]))
    assert [row["comment_id"] for row in found] == [copied["comment_id"]] and not more
    blank = copied | {"body": "", "author": ""} | {"version": "2100-01-01 00:00:00.000"}
    rewritten = [*base, _insert_recorded("feed_comments", blank | identity)]
    assert asyncio.run(store.item_comments(Reads(rewritten), "team", "acme/ENG", [7])) == (
        [],
        False,
    )
    # Past the bound, one part is read and more are said to be left.
    second = copied | {"comment_id": copied["comment_id"] + 1}
    monkeypatch.setattr(store, "MAX_RETRACTED_COMMENTS", 1)
    two = [*base, _insert_recorded("feed_comments", second | identity)]
    part, more = asyncio.run(store.item_comments(Reads(two), "team", "acme/ENG", [7]))
    # The part is the issue view's first: the higher id on a tie of stamps,
    assert [row["comment_id"] for row in part] == [second["comment_id"]] and more
    # and the newest first, whatever its id.
    newest = copied | {"comment_id": 1, "updated_at": "2025-01-03 00:00:00.000"}
    three = [*two, _insert_recorded("feed_comments", newest | identity)]
    part, more = asyncio.run(store.item_comments(Reads(three), "team", "acme/ENG", [7]))
    assert [row["comment_id"] for row in part] == [1] and more


def test_a_provider_marker_is_read_back_ignoring_case():
    identity = app.identity("team", "process:tracker-linear-feed")
    setup = [*_record()[:-1]]

    class Record:
        async def insert(self, table, rows):
            setup.extend(_insert_recorded(table, row) for row in rows)

        async def query_one(self, sql, params=None, **kwargs):
            rows = _read(setup, sql, params)
            return rows[0] if rows else None

    record = Record()
    marker = identity | {"repository": "acme/ENG", "provider": "linear"}
    asyncio.run(store.put_provider(record, marker))
    assert asyncio.run(store.provider(record, "team", "ACME/eng")) == "linear"
    assert asyncio.run(store.provider(record, "team", "acme/OPS")) is None
