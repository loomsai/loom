"""Bounded transformations for the team's tracker record, shared by its GitHub and Linear
providers."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from server.core.github_values import PAGE_SIZE
from server.core.github_values import FeedInputError as FeedInputError
from server.core.github_values import positive_id as positive_id
from server.core.github_values import repository as repository
from server.core.github_values import since_parameter as since_parameter
from server.tracker.domain.columns import COLUMNS_READ

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SECRET_PURPOSE = "tracker-github-feed"
# not a setting: a document's text stays under the document upload bound of 4,000,000 bytes.
DOCUMENT_MAX_BYTES = 3_900_000


class Scan(NamedTuple):
    """One stream's scan as a provider hands it to the engine."""

    rows_read: int
    records: dict[str, list[dict[str, Any]]]  # rows to publish, by feed table
    retracted: list[int]  # items retracted upstream, whose stored comments lose their text
    cursor: Any  # the stream's next cursor, or None to keep the stored one


class FeedCapacityError(RuntimeError):
    """The bounded scan cannot complete its current timestamp boundary."""


FILTER_KINDS = ("label", "login")


class Filters(NamedTuple):
    """The feed's two ignore lists, as the composer applies them."""

    labels: frozenset[str] = frozenset()
    logins: frozenset[str] = frozenset()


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
    allowed = {"SELECT", "INSERT", "CREATE TABLE", "CREATE VIEW", "SHOW TABLES", "SHOW COLUMNS"}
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
    kind = "github_pr" if is_pr else "github_issue"
    row = {name: column_default(family) for name, family in COLUMNS_READ[kind + "s"].items()}
    source_id = f"{repo}#{number}"
    user = data.get("user") or {}
    row.update(
        id=uuid.uuid5(uuid.NAMESPACE_DNS, f"{kind}:{source_id}"),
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


def _omitted(count: int) -> str:
    return f"{count} earlier comment{' is' if count == 1 else 's are'} not included."


def document_row(
    issue: dict[str, Any],
    comments: list[dict[str, Any]],
    *,
    private: bool,
    observed: datetime,
    ignored: Filters,
) -> dict[str, Any]:
    """One issue as one document, from its stored row and its stored comments: the title,
    a line of state and labels, the whole body, then every comment under its author and
    time, oldest first. Over `DOCUMENT_MAX_BYTES` the earliest comments are left out and
    one line says how many. An issue whose stored row holds no title, body or author was
    retracted upstream: its document is empty and marked deleted. So is the document of
    an issue that carries a label of `ignored` or whose author is one of its logins, and
    a comment by one of those logins is left out of the text."""
    gone = (
        not (issue["title"] or issue["body"] or issue["author"])
        or issue["author"] in ignored.logins
        or not ignored.labels.isdisjoint(issue["labels"])
    )
    state = "open" if utc(issue["closed_at"]) == EPOCH else "closed"
    said = sorted(
        (
            comment
            for comment in comments
            if (comment["body"] or comment["author"]) and comment["author"] not in ignored.logins
        ),
        key=lambda comment: (utc(comment["created_at"]), comment["comment_id"]),
    )
    text, omitted = "", 0
    if not gone:
        reason = f" ({issue['state_reason']})" if issue["state_reason"] else ""
        labels = f" Labels: {', '.join(issue['labels'])}." if issue["labels"] else ""
        head = f"{issue['title']}\nState: {state}{reason}.{labels}"
        if issue["body"]:
            head += "\n\n" + issue["body"]
        blocks = [
            f"{comment['author'] or 'unknown'} commented at "
            f"{utc(comment['created_at']).strftime('%Y-%m-%dT%H:%M:%SZ')}:\n{comment['body']}"
            for comment in said
        ]
        # Each part after the head costs its text and the blank line before it. The line
        # that counts the comments left out is paid for only when one is left out.
        costs = [len(block.encode()) + 2 for block in blocks]
        room = DOCUMENT_MAX_BYTES - len(head.encode())
        if sum(costs) > room:
            room -= len(_omitted(len(blocks)).encode()) + 2
            while costs and room >= costs[-1]:
                room -= costs.pop()
            omitted = len(costs)
        text = "\n\n".join([head, *([_omitted(omitted)] if omitted else []), *blocks[omitted:]])
    return dict(
        number=issue["number"],
        item_id=issue["source_id"],
        title="" if gone else issue["title"],
        body=text,
        link=issue["url"],
        labels=[] if gone else list(issue["labels"]),
        state=state,
        created_at=utc(issue["created_at"]),
        updated_at=max(utc(row["updated_at"]) for row in (issue, *said)),
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        comments_omitted=omitted,
        # The most restrictive classification of the observation, the issue and its comments.
        is_private=int(
            private or int(issue["is_private"]) or any(int(c["is_private"]) for c in comments)
        ),
        visibility_checked_at=observed.replace(microsecond=0),
        deleted=int(gone),
    )
