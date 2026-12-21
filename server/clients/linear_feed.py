"""Bounded read-only Linear GraphQL calls for a team's tracker feed.

Every scan filters by team id and an inclusive `updatedAt` window and lists newest
first. Ids and bounds travel only as variables, so the query text never varies.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

from server.clients import linear
from server.clients.github_feed import (
    PAGE_MAX_BYTES,
    SCAN_MAX_BYTES,
    Batch,
    FeedProviderError,
    FeedTokenRefused,
)

_TEAM = """
query FeedTeam($key: String!) {
  organization { urlKey }
  teams(filter: { key: { eq: $key } }) { nodes { id key archivedAt } }
}
"""

_ISSUES = """
query FeedIssues($team: ID!, $since: DateTimeOrDuration!, $until: DateTimeOrDuration!,
                 $first: Int!, $after: String) {
  issues(filter: { team: { id: { eq: $team } }, updatedAt: { gte: $since, lte: $until } },
         orderBy: updatedAt, first: $first, after: $after, includeArchived: true) {
    nodes {
      id number title description priority createdAt updatedAt completedAt canceledAt trashed
      team { id }
      state { type }
      creator { displayName }
      assignee { displayName }
      labels(first: 100) { nodes { name } }
      relations(first: 20) { nodes { type } }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_COMMENTS = """
query FeedComments($team: ID!, $since: DateTimeOrDuration!, $until: DateTimeOrDuration!,
                   $first: Int!, $after: String) {
  comments(filter: { issue: { team: { id: { eq: $team } } },
                     updatedAt: { gte: $since, lte: $until } },
           orderBy: updatedAt, first: $first, after: $after, includeArchived: true) {
    nodes {
      id body createdAt updatedAt archivedAt
      user { displayName }
      issue { number trashed archivedAt team { id } }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

STREAMS = {"items": ("issues", _ISSUES), "comments": ("comments", _COMMENTS)}


async def _query(api_key: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    try:
        # not a setting: fixed per-request ceiling inside the operator CLI turn
        async with asyncio.timeout(15):
            # The operator's feed holds no source credential and paces its own pages
            # (`linear.pause`), so it draws from no upstream budget.
            return await linear.graphql_undrawn(
                api_key, query, variables, "tracker feed", max_bytes=PAGE_MAX_BYTES, strict=True
            )
    except linear.LinearError as exc:
        # The class name is a fixed label; the error's text can quote the response.
        # Only the Linear client's refused-key class is the refused credential.
        refused = isinstance(exc, linear.CredentialRefused)
        raise (FeedTokenRefused if refused else FeedProviderError)(
            f"Linear feed {type(exc).__name__}"
        ) from None
    except TimeoutError:
        raise FeedProviderError("Linear feed TimeoutError") from None


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def team(api_key: str, key: str) -> dict[str, Any]:
    """The workspace and the teams whose key is `key`, for the visibility check."""
    return await _query(api_key, _TEAM, {"key": key})


async def pages(
    api_key: str,
    stream: str,
    team_id: str,
    since: datetime,
    until: datetime,
    *,
    max_pages: int,
) -> Batch:
    if stream not in STREAMS or not linear.valid_id(team_id) or not 2 <= max_pages <= 100:
        raise FeedProviderError("Linear feed requires a known stream, team id and 2..100 max-pages")
    field, query = STREAMS[stream]
    variables: dict[str, Any] = dict(
        team=team_id,
        since=_stamp(since),
        until=_stamp(until),
        first=linear.PAGE_SIZE,
        after=None,
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    size = 0
    for page in range(1, max_pages + 1):
        data = await _query(api_key, query, variables)
        connection = data.get(field)
        nodes = connection.get("nodes") if isinstance(connection, dict) else None
        info = connection.get("pageInfo") if isinstance(connection, dict) else None
        if (
            not isinstance(nodes, list)
            or any(not isinstance(node, dict) for node in nodes)
            or not isinstance(info, dict)
            or not isinstance(info.get("hasNextPage"), bool)
        ):
            raise FeedProviderError("Linear feed expected a connection")
        if len(nodes) > linear.PAGE_SIZE:
            raise FeedProviderError("Linear feed page exceeds its item bound")
        size += len(json.dumps(nodes))
        if size > SCAN_MAX_BYTES:
            raise FeedProviderError("Linear feed scan exceeds the size bound")
        out.extend(nodes)
        if not info["hasNextPage"]:
            return Batch(out, complete=True)
        cursor = info.get("endCursor")
        # A missing or repeated cursor would loop or stop short without saying so.
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise FeedProviderError("Linear feed page cursor is missing or repeated")
        seen.add(cursor)
        variables["after"] = cursor
        if page < max_pages:
            await linear.pause(linear.PAGE_PACE_S)
    return Batch(out, complete=False)
