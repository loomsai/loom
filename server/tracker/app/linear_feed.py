"""The Linear provider of the team's tracker feed: one team's issues and comments."""

from __future__ import annotations

from typing import Any

from server.clients import linear_feed as client
from server.tracker.domain import linear_feed as domain
from server.tracker.domain.github_feed import Scan

STREAMS = tuple(client.STREAMS)


async def observe(repo: str, api_key: str) -> tuple[int, bool, str]:
    """(folded team id, private, team id). A workspace team is never public."""
    key = domain.repository(repo).split("/")[1]
    ident, team_id = domain.team_identity(repo, await client.team(api_key, key))
    return ident, True, team_id


async def fetch(row: dict[str, Any], stream: str, state: Any, api_key: str, team_id: str) -> Scan:
    """One stream's scan; `retracted` holds the trashed issues' numbers."""
    since, until = domain.window(state)
    batch = await client.pages(api_key, stream, team_id, since, until, max_pages=row["max_pages"])
    cursor = domain.next_window(state, batch.items, complete=batch.complete)
    # A trashed issue or deleted comment is written too, without its text, so the copy
    # follows it.
    if stream == "comments":
        comments = [domain.comment_row(node, team_id) for node in batch.items]
        return Scan(len(batch.items), {"feed_comments": comments}, [], cursor)
    issues = [domain.item_row(row["repository"], node, team_id) for node in batch.items]
    # A trashed issue's stored comments lose their text with it, whether or not a comment
    # scan sees them again.
    retracted = [
        issue["number"]
        for issue, node in zip(issues, batch.items, strict=True)
        if node.get("trashed")
    ]
    return Scan(len(batch.items), {"feed_issues": issues}, retracted, cursor)
