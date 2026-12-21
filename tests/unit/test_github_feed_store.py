"""Feed content publications advance beyond every persisted record version."""

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from server.tracker.app import github_feed as app
from server.tracker.domain import github_feed as domain
from server.tracker.domain import linear_feed
from server.tracker.store import github_feed as store
from tests.unit import test_github_feed, test_linear_feed
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH

NOW = datetime(2025, 1, 2, microsecond=123000, tzinfo=UTC)
NOW_MS = int(NOW.timestamp()) * 1000 + NOW.microsecond // 1000
IDENTITY = {name: "team" if name == "org" else "-" for name in store.IDENTITY}


@pytest.mark.parametrize("table", ["github_issues", "github_prs"])
def test_a_feed_table_holds_upstream_id_and_its_view_derives_the_id_from_it(table):
    """The id follows `upstream_id`, else `source_id`, and never the visibility, so a
    visibility change or a move keeps it; the view is replaced, so `init` updates it."""
    assert store.item_columns(table)["upstream_id"] == "String"
    view = store.item_view(table)
    assert view.startswith(f"CREATE OR REPLACE VIEW {table} ")
    assert "if(i.upstream_id != '', i.upstream_id, i.source_id)" in view
    assert "'_private'" not in view


@pytest.mark.skipif(CLICKHOUSE is None, reason="no clickhouse binary")
@pytest.mark.asyncio
async def test_a_fed_row_inserts_into_the_table_the_feed_creates(tmp_path):
    """A GitHub issue and PR and a Linear issue insert into the tables the feed's own DDL
    creates: a row naming a column the table lacks would fail every publication."""
    ch = KeptCH(tmp_path, *(s for s in store.statements() if s.startswith("CREATE TABLE")))
    github, linear = "widgets/repo", "acme/ENG"
    for table, row, repo in (
        ("feed_issues", domain.item_row(github, test_github_feed.item(7), is_pr=False), github),
        ("feed_prs", domain.item_row(github, test_github_feed.item(8), is_pr=True), github),
        (
            "feed_issues",
            linear_feed.item_row(linear, test_linear_feed.issue(), test_linear_feed.TEAM),
            linear,
        ),
    ):
        await store.put_items(ch, table, [row], IDENTITY, repo)
    issues = await ch.query_all("SELECT source_id FROM feed_issues ORDER BY source_id")
    prs = await ch.query_all("SELECT source_id FROM feed_prs")
    assert [r["source_id"] for r in issues] == ["acme/ENG#7", "widgets/repo#7"]
    assert [r["source_id"] for r in prs] == ["widgets/repo#8"]


@pytest.mark.asyncio
@pytest.mark.parametrize("item_table", ["feed_issues", "feed_prs"])
async def test_item_then_comment_publication_advances_with_an_unchanged_record_clock(item_table):
    ch = RecordingCH()

    def publication_clock(sql, params):
        versions = [
            int(row["version"].timestamp()) * 1000 + row["version"].microsecond // 1000
            for call in ch.calls
            if call.kind == "insert"
            for row in call.rows
        ]
        return [{"now_ms": NOW_MS, "prior_ms": max(versions, default=0)}]

    ch.on("AS now_ms", publication_clock)
    await store.put_items(ch, item_table, [{"number": 1}], IDENTITY, "widgets/repo")
    await store.put_items(ch, "feed_comments", [{"comment_id": 1}], IDENTITY, "widgets/repo")
    item = ch.inserted(item_table)[0]["version"]
    comment = ch.inserted("feed_comments")[0]["version"]
    assert item == NOW
    assert comment == NOW + timedelta(milliseconds=1)
    assert item.microsecond % 1000 == comment.microsecond % 1000 == 0
    assert all(call.params == {"org": "team"} for call in ch.calls if call.kind == "query_one")


@pytest.mark.asyncio
async def test_publication_advances_beyond_persisted_versions_ahead_of_the_record_clock():
    ch = RecordingCH().on("AS now_ms", [{"now_ms": NOW_MS, "prior_ms": NOW_MS + 7}])
    await store.put_items(ch, "feed_comments", [{"comment_id": 1}], IDENTITY, "widgets/repo")
    assert ch.inserted("feed_comments")[0]["version"] == NOW + timedelta(milliseconds=8)


@pytest.mark.asyncio
async def test_other_repository_publication_exceeds_the_records_logical_watermark():
    ch = RecordingCH()
    await ch.insert(
        "feed_issues",
        [IDENTITY | {"repository": "widgets/first", "version": NOW + timedelta(milliseconds=7)}],
    )

    def publication_clock(sql, params):
        versions = [
            int(row["version"].timestamp()) * 1000 + row["version"].microsecond // 1000
            for call in ch.calls
            if call.kind == "insert"
            for row in call.rows
            if row["org"] == params["org"]
            and ("repo" not in params or row["repository"] == params["repo"])
        ]
        return [{"now_ms": NOW_MS, "prior_ms": max(versions, default=0)}]

    ch.on("AS now_ms", publication_clock)
    await store.put_items(ch, "feed_prs", [{"number": 1}], IDENTITY, "widgets/second")
    assert ch.inserted("feed_prs")[0]["version"] == NOW + timedelta(milliseconds=8)


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_offset_ms", [10_000, 0, -10_000])
@pytest.mark.parametrize("change", ["hide", "configure", "cursor"])
async def test_repository_controls_replace_persisted_rows_despite_clock_rollback(
    monkeypatch, prior_offset_ms, change
):
    owner = "00000000-0000-0000-0000-000000000001"
    target = "00000000-0000-0000-0000-000000000002"
    prior = NOW + timedelta(milliseconds=prior_offset_ms)
    previous_cursor = (NOW - timedelta(days=1)).isoformat()
    original = app.identity("team") | dict(
        repository="widgets/repo",
        repository_id=7,
        owner_uuid=owner,
        token_enc="sealed-secret",
        is_private=0,
        available=1,
        visible_until=NOW + timedelta(seconds=900),
        cursors=json.dumps({"items": previous_cursor}),
        max_pages=2,
        revision=uuid.uuid4(),
        version=prior,
    )
    ch = RecordingCH()
    await ch.insert(
        "feed_repositories",
        [
            original,
            original | {"repository": "widgets/other", "version": NOW + timedelta(hours=1)},
            original | {"org": "other-team", "version": NOW + timedelta(hours=2)},
        ],
    )

    def persisted(params):
        return [
            row
            for row in ch.inserted("feed_repositories")
            if row["org"] == params["org"] and row["repository"] == params["repo"]
        ]

    def publication_clock(sql, params):
        assert "WHERE org = {org:String} AND repository = {repo:String}" in sql
        assert "LIMIT 1 SETTINGS select_sequential_consistency = 1" in sql
        latest = max(row.get("version", NOW) for row in persisted(params))
        prior_ms = int(latest.timestamp()) * 1000 + latest.microsecond // 1000
        return [{"now_ms": NOW_MS, "prior_ms": prior_ms}]

    def final_repository(sql, params):
        # Model ReplacingMergeTree's maximum-version winner, including the
        # server-clock default when the writer omits an explicit version.
        return [max(persisted(params), key=lambda row: row.get("version", NOW))]

    ch.on("AS now_ms", publication_clock)
    ch.on("FROM feed_repositories FINAL", final_repository)
    ch.on("AS ms", [{"ms": NOW_MS}])
    ch.on("FROM feed_owner", [{"org": "team", "owner_uuid": owner, "schema_version": 1}])
    ch.on("FROM system.databases", [{"id": target}])
    keys = []

    @asynccontextmanager
    async def fence(key, **kwargs):
        keys.append(key)
        yield lambda uncertain: None

    monkeypatch.setattr(app, "fenced", fence)
    monkeypatch.setattr(app, "resealed", lambda *args: None)
    monkeypatch.setattr(app, "unseal", lambda *args: "read-only-secret")
    monkeypatch.setattr(app, "seal", lambda *args: "rotated-sealed")
    metadata = AsyncMock(return_value={"id": 7, "full_name": "widgets/repo", "private": False})
    monkeypatch.setattr(app.provider, "metadata", metadata)
    if change == "hide":
        metadata.side_effect = app.provider.FeedProviderError("http_404")
        with pytest.raises(app.provider.FeedProviderError):
            await app.sync(
                ch,
                org="team",
                owner_uuid=owner,
                repo="widgets/repo",
                allowed_repos={"widgets/repo"},
            )
    elif change == "configure":
        await app.configure(
            ch,
            org="team",
            owner_uuid=owner,
            repo="widgets/repo",
            token="rotated-read-only-secret",
            allowed_repos={"widgets/repo"},
            max_pages=7,
            provider_name="github",
            open_repos=set(),
        )
    else:
        assert await app._publish(
            ch,
            app._PROVIDERS["github"],
            original,
            owner,
            target,
            "items",
            domain.Scan(0, {}, [], NOW.isoformat()),
            app._Observation(7, True, NOW, ""),
        )
    written = ch.inserted("feed_repositories")[3:]
    expected_version = max(NOW, prior + timedelta(milliseconds=1))
    assert written[0]["version"] == expected_version
    assert all(row["version"] > prior and row["version"].microsecond % 1000 == 0 for row in written)
    assert all(
        before["version"] < after["version"]
        for before, after in zip(written, written[1:], strict=False)
    )
    current = await store.repository(ch, "team", "widgets/repo")
    assert current == written[-1]
    assert current["revision"] != original["revision"]
    assert keys == [f"tracker-feed.writer/{target}"]
    if change == "hide":
        assert current["available"] == 0 and current["visible_until"] == app.domain.EPOCH
        assert current["token_enc"] == original["token_enc"]
        assert current["cursors"] == original["cursors"]
    elif change == "configure":
        assert current["token_enc"] == "rotated-sealed" and current["max_pages"] == 7
        assert current["cursors"] == original["cursors"]
    else:
        assert current["is_private"] == 1 and current["available"] == 1
        assert json.loads(current["cursors"])["items"] == NOW.isoformat()
        assert current["token_enc"] == original["token_enc"]


@pytest.mark.asyncio
async def test_provider_marker_reads_the_latest_acknowledged_row_ignoring_case():
    ch = RecordingCH().on("FROM feed_providers FINAL", [{"provider": "linear"}])
    assert await store.provider(ch, "team", "ACME/eng") == "linear"
    (call,) = ch.statements("feed_providers")
    assert call.params == {"org": "team", "repo": "ACME/eng"}
    assert "lower(repository) = lower({repo:String}) LIMIT 1" in call.sql
    assert call.sql.endswith("SETTINGS select_sequential_consistency = 1")
    assert await store.provider(RecordingCH().on("FROM feed_providers", []), "team", "a/B") is None


@pytest.mark.asyncio
async def test_provider_marker_writes_only_its_columns():
    ch = RecordingCH()
    row = IDENTITY | {"repository": "acme/ENG", "provider": "linear", "token_enc": "secret"}
    await store.put_provider(ch, row)
    assert ch.inserted("feed_providers") == [
        IDENTITY | {"repository": "acme/ENG", "provider": "linear"}
    ]
    assert "feed_providers" in store.TABLES
    assert any("CREATE TABLE IF NOT EXISTS feed_providers" in sql for sql in store.statements())


@pytest.mark.asyncio
async def test_retracted_items_read_their_stored_comments_in_bounded_parts():
    stored = [{"comment_id": 1, "item_number": 7, "review": 0}]
    ch = RecordingCH().on("FROM feed_comments FINAL", stored)
    assert await store.item_comments(ch, "team", "acme/ENG", [7]) == (stored, False)
    (call,) = ch.statements("feed_comments")
    assert call.params == {
        "org": "team",
        "repo": "acme/ENG",
        "numbers": [7],
        "limit": store.MAX_RETRACTED_COMMENTS + 1,
    }
    assert "AND (body != '' OR author != '')" in call.sql
    assert call.sql.endswith("SETTINGS select_sequential_consistency = 1")
    assert await store.item_comments(RecordingCH(), "team", "acme/ENG", []) == ([], False)
    many = [{"comment_id": n} for n in range(store.MAX_RETRACTED_COMMENTS + 1)]
    part, more = await store.item_comments(
        RecordingCH().on("FROM feed_comments", many), "t", "a/B", [1]
    )
    assert len(part) == store.MAX_RETRACTED_COMMENTS and more
