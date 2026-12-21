"""The team's record tables; no copied content targets the deployment database."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core.repo_base import _CHClient
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.contract import concrete_type
from server.tracker.domain.item_ids import FAMILY_OF_TABLE, item_id_sql

IDENTITY = {
    "org": "String",
    "namespace": "String",
    "agent": "String",
    "user_id": "String",
    "session_id": "String",
    "actor": "String",
    "source_class": "String",
}
OWNER_COLUMNS = {**IDENTITY, "owner_uuid": "UUID", "schema_version": "UInt64"}
REPOSITORY_COLUMNS = {
    **IDENTITY,
    "repository": "String",
    "repository_id": "UInt64",
    "owner_uuid": "UUID",
    "token_enc": "String",
    "is_private": "UInt8",
    "available": "UInt8",
    "visible_until": "DateTime64(3, 'UTC')",
    "cursors": "String",
    "max_pages": "UInt64",
    "revision": "UUID",
}
COMMENT_COLUMNS = {
    **IDENTITY,
    "repository": "String",
    "comment_id": "UInt64",
    "item_number": "UInt64",
    "review": "UInt8",
    "is_private": "UInt8",
    "body": "String",
    "author": "String",
    "created_at": "DateTime64(3, 'UTC')",
    "updated_at": "DateTime64(3, 'UTC')",
}
# Which provider feeds a repository; a repository without a row is a GitHub one.
PROVIDER_COLUMNS = {**IDENTITY, "repository": "String", "provider": "String"}
# One issue as one document: its whole body and every comment, composed from the stored rows.
DOCUMENT_COLUMNS = {
    **IDENTITY,
    "repository": "String",
    "number": "UInt64",
    "item_id": "String",
    "title": "String",
    "body": "String",
    "link": "String",
    "labels": "Array(String)",
    "state": "String",
    "created_at": "DateTime64(3, 'UTC')",
    "updated_at": "DateTime64(3, 'UTC')",
    "content_sha256": "String",
    "comments_omitted": "UInt32",
    "is_private": "UInt8",
    "visibility_checked_at": "DateTime('UTC')",
    "deleted": "UInt8",
}
# The ignore lists of the record: one row per label, login or comment login, retired by
# `deleted`.
FILTER_COLUMNS = {**IDENTITY, "kind": "String", "value": "String", "deleted": "UInt8"}
TABLES = (
    "feed_owner",
    "feed_repositories",
    "feed_issues",
    "feed_prs",
    "feed_comments",
    "feed_providers",
    "feed_documents",
    "feed_filters",
)
VIEWS = ("github_issues", "github_prs", "edges", "documents")


def owner_tag(org: str, owner_uuid: str) -> str:
    return "loom-github-feed:" + hashlib.sha256(f"{org}\0{owner_uuid}".encode()).hexdigest()


async def claim_owner(ch: _CHClient, org: str, owner_uuid: str) -> None:
    # CREATE's COMMENT grammar requires a literal. The generated tag contains
    # only a fixed prefix and hexadecimal digest, never caller-provided SQL.
    tag = owner_tag(org, owner_uuid)
    await ch.execute(statements()[0] + f" COMMENT '{tag}'")


async def owner_marker(ch: _CHClient) -> str:
    row = await ch.query_one(
        "SELECT comment FROM system.tables WHERE database = currentDatabase() "
        "AND name = 'feed_owner' LIMIT 1"
    )
    return str(row["comment"]) if row else ""


def create_table(name: str, columns: dict[str, str], key: str) -> str:
    if name not in TABLES:
        raise ValueError("unknown feed table")
    fields = ", ".join(f"`{column}` {kind}" for column, kind in columns.items())
    return (
        f"CREATE TABLE IF NOT EXISTS {name} ({fields}, "
        "version DateTime64(3, 'UTC') DEFAULT now64(3)) "
        f"ENGINE = ReplacingMergeTree(version) ORDER BY ({key})"
    )


def item_columns(table: str) -> dict[str, str]:
    return {
        **IDENTITY,
        "repository": "String",
        **{
            name: "Nullable(UInt64)"
            if name in {"has_test", "review_requests_test"}
            else concrete_type(kind)
            for name, kind in COLUMNS_READ[table].items()
        },
    }


def item_view(table: str) -> str:
    """The definer view of an item table. Its `id` follows the item's stable upstream id,
    else its `source_id`, so a visibility change or a move keeps it; a row stored before
    the record held `upstream_id` reads `''` there until its next fetch."""
    if table not in {"github_issues", "github_prs"}:
        raise ValueError("unknown feed view")
    raw = "feed_issues" if table == "github_issues" else "feed_prs"
    private = "greatest(r.is_private, i.is_private, ifNull(c.is_private, 0))"
    ident = item_id_sql(
        FAMILY_OF_TABLE[table], "if(i.upstream_id != '', i.upstream_id, i.source_id)"
    )
    columns = []
    for column in COLUMNS_READ[table]:
        expression = f"i.`{column}`"
        if column == "id":
            expression = ident
        elif column == "is_private":
            expression = private
        elif column == "body":
            expression = "concat(substringUTF8(i.body, 1, 32768), '\\n', ifNull(c.comments, ''))"
        elif column == "updated_at":
            expression = "greatest(i.version, ifNull(c.published_at, i.version))"
        columns.append(f"{expression} AS `{column}`")
    # replaced, so an older record's view takes the current id
    return f"""CREATE OR REPLACE VIEW {table} DEFINER = CURRENT_USER SQL SECURITY DEFINER AS
SELECT {", ".join(columns)}
FROM {raw} AS i FINAL
INNER JOIN feed_repositories AS r FINAL ON i.org = r.org AND i.repository = r.repository
INNER JOIN feed_owner AS o FINAL ON i.org = o.org AND r.owner_uuid = o.owner_uuid
LEFT JOIN (
    SELECT org, repository, item_number, max(version) AS published_at,
           max(is_private) AS is_private,
           arrayStringConcat(arrayMap(x -> x.4, groupArraySorted(64)(
               tuple(-toUnixTimestamp64Milli(updated_at), -toInt16(review),
                     -toInt128(comment_id), substringUTF8(body, 1, 2048))
           )), '\\n') AS comments
    FROM feed_comments FINAL GROUP BY org, repository, item_number
) AS c ON i.org = c.org AND i.repository = c.repository AND i.number = c.item_number
WHERE r.available = 1 AND r.visible_until > now64(3)"""


def document_view() -> str:
    """The issue documents as a document source reads them. `changed_at` is the row's
    version, the key a reader lists by; `fresh_until` is the repository's `visible_until`,
    after which the reader takes the view for stale. Privacy is the most restrictive of
    the repository's and the row's."""
    return """CREATE VIEW IF NOT EXISTS documents DEFINER = CURRENT_USER SQL SECURITY DEFINER AS
SELECT d.item_id AS item_id, d.repository AS repository, d.title AS title, d.body AS body,
       d.link AS link,
       arrayConcat(d.labels, [concat('state:', d.state)]) AS tags,
       d.created_at AS created_at, d.updated_at AS updated_at, d.version AS changed_at,
       d.content_sha256 AS content_sha256,
       greatest(r.is_private, d.is_private) AS is_private, d.deleted AS deleted,
       r.visible_until AS fresh_until
FROM feed_documents AS d FINAL
INNER JOIN feed_repositories AS r FINAL ON d.org = r.org AND d.repository = r.repository
INNER JOIN feed_owner AS o FINAL ON d.org = o.org AND r.owner_uuid = o.owner_uuid"""


def statements() -> list[str]:
    return [
        create_table("feed_owner", OWNER_COLUMNS, "org"),
        create_table("feed_repositories", REPOSITORY_COLUMNS, "org, repository"),
        create_table("feed_issues", item_columns("github_issues"), "org, repository, number"),
        create_table("feed_prs", item_columns("github_prs"), "org, repository, number"),
        create_table("feed_comments", COMMENT_COLUMNS, "org, repository, review, comment_id"),
        create_table("feed_providers", PROVIDER_COLUMNS, "org, repository"),
        create_table("feed_documents", DOCUMENT_COLUMNS, "org, repository, number"),
        create_table("feed_filters", FILTER_COLUMNS, "org, kind, value"),
        # an older record's item tables gain the column before the views read it
        "ALTER TABLE feed_issues ADD COLUMN IF NOT EXISTS `upstream_id` String DEFAULT ''",
        "ALTER TABLE feed_prs ADD COLUMN IF NOT EXISTS `upstream_id` String DEFAULT ''",
        item_view("github_issues"),
        item_view("github_prs"),
        """CREATE VIEW IF NOT EXISTS edges DEFINER = CURRENT_USER SQL SECURITY DEFINER AS
SELECT toUUID('00000000-0000-0000-0000-000000000000') AS from_id,
       '' AS from_type, from_id AS to_id, '' AS to_type, '' AS rel_type,
       toDateTime(0) AS created_at WHERE 0""",
        document_view(),
    ]


async def clock(ch: _CHClient) -> datetime:
    row = await ch.query_one("SELECT toUInt64(toUnixTimestamp64Milli(now64(3))) AS ms")
    if not row:
        raise ValueError("record clock is unavailable")
    return datetime.fromtimestamp(int(row["ms"]) / 1000, UTC)


async def database_uuid(ch: _CHClient) -> str:
    row = await ch.query_one(
        "SELECT toString(uuid) AS id FROM system.databases WHERE name = currentDatabase() LIMIT 1"
    )
    if not row or not row["id"] or row["id"] == "00000000-0000-0000-0000-000000000000":
        raise ValueError("feed requires a database with a stable UUID")
    return str(row["id"])


async def owner(ch: _CHClient) -> dict[str, Any] | None:
    return await ch.query_one(
        "SELECT * FROM feed_owner FINAL LIMIT 1 SETTINGS select_sequential_consistency = 1"
    )


async def objects(ch: _CHClient) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT name FROM system.tables WHERE database = currentDatabase() LIMIT 100"
    )


async def table_engines(ch: _CHClient) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT name, engine FROM system.tables WHERE database = currentDatabase() "
        "AND name IN {tables:Array(String)} LIMIT {limit:UInt64} "
        "SETTINGS select_sequential_consistency = 1",
        {"tables": list(TABLES), "limit": len(TABLES)},
    )


async def put_repository(ch: _CHClient, row: dict[str, Any]) -> None:
    """Replace control state under the record writer's lease, even after clock rollback."""
    clock_row = await ch.query_one(
        """SELECT toUnixTimestamp64Milli(now64(3)) AS now_ms,
       toUnixTimestamp64Milli(max(version)) AS prior_ms
FROM feed_repositories WHERE org = {org:String} AND repository = {repo:String}
LIMIT 1 SETTINGS select_sequential_consistency = 1""",
        {"org": row["org"], "repo": row["repository"]},
    )
    if not clock_row:
        raise ValueError("repository publication clock is unavailable")
    published_ms = max(int(clock_row["now_ms"]), int(clock_row["prior_ms"]) + 1)
    version = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=published_ms)
    await ch.insert(
        "feed_repositories", [{key: row[key] for key in REPOSITORY_COLUMNS} | {"version": version}]
    )


async def repository(ch: _CHClient, org: str, repo: str) -> dict[str, Any] | None:
    return await ch.query_one(
        "SELECT * FROM feed_repositories FINAL "
        "WHERE org = {org:String} AND lower(repository) = lower({repo:String}) LIMIT 1 "
        "SETTINGS select_sequential_consistency = 1",
        {"org": org, "repo": repo},
    )


async def repositories(ch: _CHClient, org: str, after: str, limit: int) -> list[dict[str, Any]]:
    """Up to `limit` repository rows of the organization above `after`, by name."""
    return await ch.query_all(
        "SELECT * FROM feed_repositories FINAL "
        "PREWHERE org = {org:String} AND repository > {after:String} "
        "ORDER BY repository LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
        {"org": org, "after": after, "limit": limit},
    )


async def provider(ch: _CHClient, org: str, repo: str) -> str | None:
    row = await ch.query_one(
        "SELECT provider FROM feed_providers FINAL "
        "WHERE org = {org:String} AND lower(repository) = lower({repo:String}) LIMIT 1 "
        "SETTINGS select_sequential_consistency = 1",
        {"org": org, "repo": repo},
    )
    return str(row["provider"]) if row else None


# not a setting: the stored comments one turn rewrites for the items it retracts.
MAX_RETRACTED_COMMENTS = 10000


async def item_comments(
    ch: _CHClient, org: str, repo: str, numbers: Sequence[int]
) -> tuple[list[dict[str, Any]], bool]:
    """Up to MAX_RETRACTED_COMMENTS stored comments of `numbers` that still carry text or
    an author, newest first as the issue view orders each issue's comments, and whether
    more are left."""
    if not numbers:
        return [], False
    rows = await ch.query_all(
        "SELECT comment_id, item_number, review, created_at, updated_at FROM feed_comments FINAL "
        "WHERE org = {org:String} AND repository = {repo:String} "
        "AND item_number IN {numbers:Array(UInt64)} AND (body != '' OR author != '') "
        "ORDER BY updated_at DESC, review DESC, comment_id DESC "
        "LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
        {"org": org, "repo": repo, "numbers": list(numbers), "limit": MAX_RETRACTED_COMMENTS + 1},
    )
    return rows[:MAX_RETRACTED_COMMENTS], len(rows) > MAX_RETRACTED_COMMENTS


async def put_provider(ch: _CHClient, row: dict[str, Any]) -> None:
    """Record a repository's provider under the record writer's lease."""
    await ch.insert("feed_providers", [{key: row[key] for key in PROVIDER_COLUMNS}])


async def put_items(
    ch: _CHClient, table: str, rows: list[dict[str, Any]], identity: dict[str, str], repo: str
) -> None:
    """Publish a batch under the record writer's lease."""
    if table not in {"feed_issues", "feed_prs", "feed_comments"}:
        raise ValueError("unknown feed record table")
    if not rows:
        return
    clock_row = await ch.query_one(
        """SELECT toUnixTimestamp64Milli(now64(3)) AS now_ms, max(published_ms) AS prior_ms
FROM (
    SELECT toUnixTimestamp64Milli(max(version)) AS published_ms
    FROM feed_issues WHERE org = {org:String}
    UNION ALL
    SELECT toUnixTimestamp64Milli(max(version)) AS published_ms
    FROM feed_prs WHERE org = {org:String}
    UNION ALL
    SELECT toUnixTimestamp64Milli(max(version)) AS published_ms
    FROM feed_comments WHERE org = {org:String}
) LIMIT 1 SETTINGS select_sequential_consistency = 1""",
        {"org": identity["org"]},
    )
    if not clock_row:
        raise ValueError("record publication clock is unavailable")
    published_ms = max(int(clock_row["now_ms"]), int(clock_row["prior_ms"]) + 1)
    version = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=published_ms)
    await ch.insert(
        table, [row | identity | {"repository": repo, "version": version} for row in rows]
    )


async def issue_numbers(ch: _CHClient, org: str, repo: str, after: int, limit: int) -> list[int]:
    """Up to `limit` stored issue numbers of the repository above `after`, ascending."""
    rows = await ch.query_all(
        "SELECT number FROM feed_issues FINAL "
        "WHERE org = {org:String} AND repository = {repo:String} AND number > {after:UInt64} "
        "ORDER BY number LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
        {"org": org, "repo": repo, "after": after, "limit": limit},
    )
    return [int(row["number"]) for row in rows]


# not a setting: the comments whose rows one statement reads by key.
COMMENT_BATCH = 500


async def document_sources(
    ch: _CHClient, org: str, repo: str, numbers: Sequence[int]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The stored issues among `numbers` and every comment on them: what their documents
    are composed from. A pull request's number names no issue row, and its comments are
    not read."""
    if not numbers:
        return [], []
    params = {"org": org, "repo": repo, "numbers": list(numbers), "limit": len(numbers)}
    issues = await ch.query_all(
        "SELECT number, source_id, url, title, body, author, labels, created_at, updated_at, "
        "closed_at, state_reason, is_private FROM feed_issues FINAL "
        "WHERE org = {org:String} AND repository = {repo:String} "
        "AND number IN {numbers:Array(UInt64)} "
        "ORDER BY number LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
        params,
    )
    if not issues:
        return [], []
    # `item_number` is outside the sort key, so a filter on it does not narrow what a
    # FINAL read takes from disk: this read names no body, and the reads below take
    # bodies only in the granules of the keys it found. No row limit: a document holds
    # every comment, and the composer bounds the text it keeps of them.
    found = await ch.query_all(
        "SELECT comment_id FROM feed_comments FINAL "
        "WHERE org = {org:String} AND repository = {repo:String} AND review = 0 "
        "AND item_number IN {numbers:Array(UInt64)} "
        "SETTINGS select_sequential_consistency = 1",
        {"org": org, "repo": repo, "numbers": [int(issue["number"]) for issue in issues]},
    )
    # Ascending, so each statement names one range of the key and two statements share
    # at most the granule between their ranges.
    ids = sorted(int(row["comment_id"]) for row in found)
    comments: list[dict[str, Any]] = []
    for start in range(0, len(ids), COMMENT_BATCH):
        batch = ids[start : start + COMMENT_BATCH]
        # PREWHERE names sort key columns only, which every version of a row shares, so
        # it is exact before the merge.
        comments += await ch.query_all(
            "SELECT comment_id, item_number, body, author, created_at, updated_at, is_private "
            "FROM feed_comments FINAL "
            "PREWHERE org = {org:String} AND repository = {repo:String} AND review = 0 "
            "AND comment_id IN {ids:Array(UInt64)} "
            "LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
            {"org": org, "repo": repo, "ids": batch, "limit": len(batch)},
        )
    return issues, comments


async def _document_version(ch: _CHClient, org: str) -> int:
    """The next document version in milliseconds: the later of the record clock and one
    millisecond beyond every stored document of the organization."""
    clock_row = await ch.query_one(
        """SELECT toUnixTimestamp64Milli(now64(3)) AS now_ms,
       toUnixTimestamp64Milli(max(version)) AS prior_ms
FROM feed_documents WHERE org = {org:String}
LIMIT 1 SETTINGS select_sequential_consistency = 1""",
        {"org": org},
    )
    if not clock_row:
        raise ValueError("document publication clock is unavailable")
    return max(int(clock_row["now_ms"]), int(clock_row["prior_ms"]) + 1)


async def put_documents(
    ch: _CHClient, rows: list[dict[str, Any]], identity: dict[str, str], repo: str
) -> None:
    """Publish composed documents under the record writer's lease."""
    if not rows:
        return
    published_ms = await _document_version(ch, identity["org"])
    version = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=published_ms)
    await ch.insert(
        "feed_documents",
        [row | identity | {"repository": repo, "version": version} for row in rows],
    )


# not a setting: the documents one statement writes again as private.
MARK_BATCH = 500


async def mark_documents_private(ch: _CHClient, org: str, repo: str, observed: datetime) -> None:
    """Write the repository's public documents again as private, observed at `observed`,
    under the record writer's lease. The new version moves `changed_at`, so a reader that
    lists by it reads the change. With no public document it reads their keys and writes
    nothing."""
    values = {
        "is_private": "1",
        "visibility_checked_at": "toDateTime({observed:UInt32}, 'UTC')",
    }
    columns = ", ".join(f"`{column}`" for column in DOCUMENT_COLUMNS)
    selected = ", ".join(values.get(column, f"`{column}`") for column in DOCUMENT_COLUMNS)
    after = 0
    while True:
        # `is_private` is outside the sort key, so a filter on it does not narrow what a
        # FINAL read takes from disk: this read names no body, and the write below reads
        # bodies only in the granules of the keys it found.
        found = await ch.query_all(
            "SELECT number FROM feed_documents FINAL "
            "WHERE org = {org:String} AND repository = {repo:String} "
            "AND number > {after:UInt64} AND is_private = 0 "
            "ORDER BY number LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
            {"org": org, "repo": repo, "after": after, "limit": MARK_BATCH},
        )
        numbers = [int(row["number"]) for row in found]
        if not numbers:
            return
        # The filter sits in the inner query: an outer one would read the written value.
        # PREWHERE names sort key columns only, which every version of a row shares, so
        # it is exact before the merge.
        await ch.execute(
            f"INSERT INTO feed_documents ({columns}, version) "
            f"SELECT {selected}, fromUnixTimestamp64Milli({{version:Int64}}, 'UTC') FROM ("
            "SELECT * FROM feed_documents FINAL "
            "PREWHERE org = {org:String} AND repository = {repo:String} "
            "AND number IN {numbers:Array(UInt64)} WHERE is_private = 0 "
            "SETTINGS select_sequential_consistency = 1)",
            {
                "org": org,
                "repo": repo,
                "numbers": numbers,
                "observed": int(observed.timestamp()),
                "version": await _document_version(ch, org),
            },
        )
        if len(numbers) < MARK_BATCH:
            return
        after = numbers[-1]


async def private_documents(ch: _CHClient, org: str, repo: str, numbers: Sequence[int]) -> set[int]:
    """The numbers among `numbers` whose stored document is private. The read names no
    body."""
    if not numbers:
        return set()
    # PREWHERE names sort key columns only, which every version of a row shares, so it
    # is exact before the merge; `is_private` is read from the merged row.
    rows = await ch.query_all(
        "SELECT number FROM feed_documents FINAL "
        "PREWHERE org = {org:String} AND repository = {repo:String} "
        "AND number IN {numbers:Array(UInt64)} WHERE is_private = 1 "
        "LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
        {"org": org, "repo": repo, "numbers": list(numbers), "limit": len(numbers)},
    )
    return {int(row["number"]) for row in rows}


async def document_count(ch: _CHClient, org: str, repo: str) -> int:
    """How many documents of the repository are not deleted."""
    row = await ch.query_one(
        "SELECT count() AS documents FROM feed_documents FINAL "
        "WHERE org = {org:String} AND repository = {repo:String} AND deleted = 0 "
        "LIMIT 1 SETTINGS select_sequential_consistency = 1",
        {"org": org, "repo": repo},
    )
    return int(row["documents"]) if row else 0


# not a setting: the values the ignore lists hold together; one read takes them all.
MAX_FILTERS = 1000


async def filters(ch: _CHClient, org: str) -> list[dict[str, Any]]:
    """The `kind` and `value` of every label, login and comment login on the ignore
    lists."""
    # PREWHERE names a sort key column only, which every version of a row shares, so it
    # is exact before the merge; `deleted` is read from the merged row.
    return await ch.query_all(
        "SELECT kind, value FROM feed_filters FINAL PREWHERE org = {org:String} "
        "WHERE deleted = 0 ORDER BY kind, value LIMIT {limit:UInt64} "
        "SETTINGS select_sequential_consistency = 1",
        {"org": org, "limit": MAX_FILTERS},
    )


async def put_filters(ch: _CHClient, rows: list[dict[str, Any]]) -> None:
    """Write list rows under the record writer's lease, each above its key's stored
    version, so a value taken off a list and put back reads as the last write."""
    clock_row = await ch.query_one(
        """SELECT toUnixTimestamp64Milli(now64(3)) AS now_ms,
       toUnixTimestamp64Milli(max(version)) AS prior_ms
FROM feed_filters WHERE org = {org:String}
LIMIT 1 SETTINGS select_sequential_consistency = 1""",
        {"org": rows[0]["org"]},
    )
    if not clock_row:
        raise ValueError("filter publication clock is unavailable")
    published_ms = max(int(clock_row["now_ms"]), int(clock_row["prior_ms"]) + 1)
    version = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=published_ms)
    await ch.insert(
        "feed_filters",
        [{key: row[key] for key in FILTER_COLUMNS} | {"version": version} for row in rows],
    )


async def hidden_counts(
    ch: _CHClient, org: str, labels: Sequence[str], logins: Sequence[str]
) -> tuple[dict[str, int], dict[str, int]]:
    """For each of `labels`, how many stored issues carry it, and for each of `logins`,
    how many it wrote: the documents each value hides. Neither read names a body."""
    by_label: dict[str, int] = {}
    by_login: dict[str, int] = {}
    if labels:
        rows = await ch.query_all(
            "SELECT arrayJoin(arrayIntersect(labels, {values:Array(String)})) AS value, "
            "count() AS issues FROM feed_issues FINAL PREWHERE org = {org:String} "
            "GROUP BY value LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
            {"org": org, "values": list(labels), "limit": len(labels)},
        )
        by_label = {str(row["value"]): int(row["issues"]) for row in rows}
    if logins:
        rows = await ch.query_all(
            "SELECT author AS value, count() AS issues FROM feed_issues FINAL "
            "PREWHERE org = {org:String} WHERE author IN {values:Array(String)} "
            "GROUP BY value LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
            {"org": org, "values": list(logins), "limit": len(logins)},
        )
        by_login = {str(row["value"]): int(row["issues"]) for row in rows}
    return by_label, by_login


async def hidden_comment_counts(ch: _CHClient, org: str, logins: Sequence[str]) -> dict[str, int]:
    """For each of `logins`, how many stored issue comments it wrote: the comments the
    comment list hides. A pull request's conversation comments are in no document and are
    not counted. The read names no body."""
    if not logins:
        return {}
    # PREWHERE names sort key columns only, which every version of a row shares, so it is
    # exact before the merge; `author` is read from the merged row, which a retraction
    # empties.
    rows = await ch.query_all(
        "SELECT author AS value, count() AS comments FROM feed_comments FINAL "
        "PREWHERE org = {org:String} AND review = 0 "
        "WHERE author IN {values:Array(String)} AND (repository, item_number) IN "
        "(SELECT repository, number FROM feed_issues WHERE org = {org:String}) "
        "GROUP BY value LIMIT {limit:UInt64} SETTINGS select_sequential_consistency = 1",
        {"org": org, "values": list(logins), "limit": len(logins)},
    )
    return {str(row["value"]): int(row["comments"]) for row in rows}
