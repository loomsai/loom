"""Bounded transformations for the team's tracker record, shared by its GitHub and Linear
providers."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple
from urllib.parse import urlsplit

from server.core.github_values import PAGE_SIZE
from server.core.github_values import FeedInputError as FeedInputError
from server.core.github_values import positive_id as positive_id
from server.core.github_values import repository as repository
from server.core.github_values import since_parameter as since_parameter
from server.knowledge.domain.kinds.issues import (
    IgnoreLists,
    IssueComment,
    IssueRecord,
    compose_issue,
)
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.item_ids import item_id

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SECRET_PURPOSE = "tracker-github-feed"


class Scan(NamedTuple):
    """One stream's scan as a provider hands it to the engine."""

    rows_read: int
    records: dict[str, list[dict[str, Any]]]  # rows to publish, by feed table
    retracted: list[int]  # items retracted upstream, whose stored comments lose their text
    cursor: Any  # the stream's next cursor, or None to keep the stored one


class FeedCapacityError(RuntimeError):
    """The bounded scan cannot complete its current timestamp boundary."""


FILTER_KINDS = ("label", "login", "comment_login")


class Filters(NamedTuple):
    """The feed's three ignore lists: issues with a label, issues and comments by a login,
    and comments alone by a comment login."""

    labels: frozenset[str] = frozenset()
    logins: frozenset[str] = frozenset()
    comment_logins: frozenset[str] = frozenset()


def filter_changes(
    add: dict[str, list[str]], remove: dict[str, list[str]]
) -> dict[tuple[str, str], int]:
    """The requested changes of the ignore lists: each `(kind, value)` with the `deleted`
    mark its row takes. A value matches a stored label or login exactly, so one that no
    stored row can hold is refused, as is one both added and removed."""
    changes: dict[tuple[str, str], int] = {}
    for deleted, values in ((0, add), (1, remove)):
        for kind in FILTER_KINDS:
            for value in values.get(kind) or ():
                # A stored label or login holds at most 256 characters.
                if not 1 <= len(value) <= 256:
                    raise FeedInputError("an ignored label or login is 1 to 256 characters")
                if changes.setdefault((kind, value), deleted) != deleted:
                    raise FeedInputError("a label or login is both added and removed")
    return changes


def writer_grants(lines: list[str], database: str) -> None:
    """Accept dedicated direct grants, refusing unknown or role-derived authority."""
    quoted = "`" + database.replace("\\", "\\\\").replace("`", "\\`") + "`"
    record_scopes = {database + ".*", quoted + ".*"}
    metadata_scopes = {
        f"{db}.{table}"
        for db in ("system", "`system`")
        for name in ("columns", "tables", "databases")
        for table in (name, f"`{name}`")
    }
    # `init` adds a column an older record's item tables lack and replaces its views
    allowed = {
        "SELECT",
        "INSERT",
        "CREATE TABLE",
        "CREATE VIEW",
        "ALTER ADD COLUMN",
        "DROP VIEW",
        "SHOW TABLES",
        "SHOW COLUMNS",
    }
    if not lines:
        raise FeedInputError("writer grants could not be verified")
    for line in lines:
        types, on, rest = line.removeprefix("GRANT ").partition(" ON ")
        scope, to, recipient = rest.rpartition(" TO ")
        access = {name.strip().upper() for name in types.split(",")}
        if (
            not line.startswith("GRANT ")
            or not on
            or not to
            or not recipient
            or " WITH " in recipient.upper()
            or not (
                scope in record_scopes
                and access <= allowed
                or scope in metadata_scopes
                and access == {"SELECT"}
            )
        ):
            raise FeedInputError("writer grants must be direct and limited to the feed database")


def timestamp(value: Any, *, optional: bool = False) -> datetime:
    if not value and optional:
        return EPOCH
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("missing timezone")
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise FeedInputError("invalid upstream timestamp") from exc


def next_cursor(
    items: list[dict[str, Any]], *, complete: bool, previous: datetime | None
) -> datetime | None:
    if not items:
        return previous
    stamps = [timestamp(item.get("updated_at")) for item in items]
    # Provider ordering can carry high updated_at outliers. The beginning of
    # the final page is a conservative replay boundary; its maximum is not.
    boundary = max(stamps) if complete else min(stamps[-PAGE_SIZE:])
    if not complete and previous is not None and boundary <= previous:
        raise FeedCapacityError("timestamp boundary exceeds the page budget; increase max-pages")
    return max(previous or EPOCH, boundary)


def column_default(family: str) -> Any:
    if family.startswith("Array("):
        return []
    if family == "String":
        return ""
    if family == "DateTime":
        return EPOCH
    if family == "UUID":
        return uuid.UUID(int=0)
    return 0


def names(value: Any, key: str) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(row.get(key) or "")[:256] for row in value if isinstance(row, dict)][:100]


def item_row(repo: str, data: dict[str, Any], *, is_pr: bool) -> dict[str, Any]:
    repo = repository(repo)
    number = positive_id(data.get("number"))
    table = "github_prs" if is_pr else "github_issues"
    row = {name: column_default(family) for name, family in COLUMNS_READ[table].items()}
    source_id = f"{repo}#{number}"
    # the host's global node id, which a transfer or a visibility change keeps
    upstream_id = str(data.get("node_id") or "")[:128]
    user = data.get("user") or {}
    row.update(
        id=item_id("change" if is_pr else "issue", upstream_id or source_id),
        upstream_id=upstream_id,
        source_id=source_id,
        number=number,
        url=f"https://github.com/{repo}/{'pull' if is_pr else 'issues'}/{number}",
        title=str(data.get("title") or "")[:1024],
        body=str(data.get("body") or "")[:65536],
        author=str(user.get("login") or "")[:256],
        created_at=timestamp(data.get("created_at")),
        updated_at=timestamp(data.get("updated_at")),
        closed_at=timestamp(data.get("closed_at"), optional=True),
        has_test=None,
    )
    if is_pr:
        merged = timestamp(data.get("merged_at"), optional=True)
        row.update(
            pr_number=number,
            state="merged" if merged != EPOCH else str(data.get("state") or ""),
            is_merged=int(merged != EPOCH),
            merged_at=merged,
            review_requests_test=None,
            base_branch=str((data.get("base") or {}).get("ref") or "")[:256],
            additions=max(0, int(data.get("additions") or 0)),
            deletions=max(0, int(data.get("deletions") or 0)),
        )
    else:
        row.update(
            labels=names(data.get("labels"), "name"),
            assignees=names(data.get("assignees"), "login"),
            state_reason=str(data.get("state_reason") or "")[:64],
        )
    return row


def comment_row(repo: str, data: dict[str, Any], *, review: bool) -> dict[str, Any]:
    repo = repository(repo)
    url = str(data.get("pull_request_url" if review else "issue_url") or "")
    parsed = urlsplit(url)
    owner, _, path = parsed.path.removeprefix("/repos/").partition("/")
    name, _, _ = path.partition("/")
    prefix = f"/repos/{owner}/{name}/{'pulls' if review else 'issues'}/"
    suffix = parsed.path.removeprefix(prefix)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "api.github.com"
        or f"{owner}/{name}".lower() != repo.lower()
        or not parsed.path.startswith(prefix)
        or not suffix.isdecimal()
        or int(suffix) <= 0
        or parsed.query
        or parsed.fragment
    ):
        raise FeedInputError("comment parent does not match the configured repository")
    ident = positive_id(data.get("id"))
    return dict(
        comment_id=ident,
        item_number=positive_id(int(suffix)),
        review=int(review),
        body=str(data.get("body") or "")[:65536],
        author=str((data.get("user") or {}).get("login") or "")[:256],
        created_at=timestamp(data.get("created_at")),
        updated_at=timestamp(data.get("updated_at")),
    )


def utc(value: datetime) -> datetime:
    """A stored time in UTC; the record's client returns it without a zone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def document_row(
    issue: dict[str, Any],
    comments: list[dict[str, Any]],
    *,
    repo: str,
    container_label: Literal["Repository", "Team"],
    private: bool,
    observed: datetime,
    ignored: Filters,
) -> dict[str, Any]:
    """One issue as one document, from its stored row and its stored comments, composed by
    the shared issue composer (`compose_issue`). An issue whose stored row holds no title,
    body or author was retracted upstream: its document is empty and marked deleted. So is
    the document of an issue that carries a label of `ignored` or whose author is one of
    its logins. A comment by one of its logins or comment logins is left out of the text.
    Every row's labels start with `repository:<repo>`, so a reader that keeps only a row's
    first tags keeps it whatever the labels."""
    state = "open" if utc(issue["closed_at"]) == EPOCH else "closed"
    # Stored order is not time order: comments of one time keep their id order.
    listed = sorted(
        (comment for comment in comments if comment["body"] or comment["author"]),
        key=lambda comment: (utc(comment["created_at"]), comment["comment_id"]),
    )
    lists = IgnoreLists(
        labels=ignored.labels,
        issue_authors=ignored.logins,
        comment_authors=ignored.logins | ignored.comment_logins,
    )
    composed = None
    if issue["title"] or issue["body"] or issue["author"]:
        number = issue["number"]
        composed = compose_issue(
            IssueRecord(
                number=(
                    f"{repo.partition('/')[2]}-{number}"
                    if container_label == "Team"
                    else f"#{number}"
                ),
                title=issue["title"],
                url=issue["url"],
                container_label=container_label,
                container=repo,
                state=state + (f" ({issue['state_reason']})" if issue["state_reason"] else ""),
                labels=tuple(issue["labels"]),
                author=issue["author"],
                author_id=issue["author"],
                author_non_human=issue["author"].endswith("[bot]"),
                opened_at=utc(issue["created_at"]),
                body=issue["body"],
                comments=tuple(
                    IssueComment(
                        author=comment["author"],
                        author_id=comment["author"],
                        non_human=comment["author"].endswith("[bot]"),
                        created_at=utc(comment["created_at"]),
                        url="",
                        body=comment["body"],
                        hidden=False,
                    )
                    for comment in listed
                ),
            ),
            lists,
        )
    text = composed.text if composed else ""
    kept = [comment for comment in listed if comment["author"] not in lists.comment_authors]
    return dict(
        number=issue["number"],
        item_id=issue["source_id"],
        title=issue["title"] if composed else "",
        body=text,
        link=issue["url"],
        labels=[f"repository:{repo}", *(issue["labels"] if composed else [])],
        state=state,
        created_at=utc(issue["created_at"]),
        updated_at=max(utc(row["updated_at"]) for row in (issue, *kept)),
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        comments_omitted=composed.cut_comments if composed else 0,
        # The most restrictive classification of the observation, the issue and its comments.
        is_private=int(
            private or int(issue["is_private"]) or any(int(c["is_private"]) for c in comments)
        ),
        visibility_checked_at=observed.replace(microsecond=0),
        deleted=int(composed is None),
    )
