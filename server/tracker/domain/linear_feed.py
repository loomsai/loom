"""Bounded transformations for the team's Linear record.

A Linear team is stored as the repository `<workspace urlKey>/<TEAM key>`, so its
issues share the GitHub issue view and its `source_id` filter (`acme/ENG#123`).
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.github_feed import (
    EPOCH,
    FeedCapacityError,
    FeedInputError,
    column_default,
    names,
    positive_id,
    timestamp,
)
from server.tracker.domain.item_ids import item_id

SECRET_PURPOSE = "tracker-linear-feed"
SEVERITY = {1: "critical", 2: "major", 3: "medium", 4: "low"}
# The upper bound of a window with no backfill in progress, so the query text and
# its variable types stay the same on every turn.
FAR_FUTURE = datetime(9999, 12, 31, 23, 59, 59, 999000, tzinfo=UTC)
_STATE_KEYS = ({"since"}, {"since", "until", "next"})


def repository(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9-]{0,63}/[A-Za-z0-9]{1,16}", value
    ):
        raise FeedInputError("a Linear repository must be workspace/TEAM")
    return value


def _uuid(value: Any) -> str:
    """A Linear id in its canonical lower-case form; anything else is refused."""
    try:
        parsed = str(uuid.UUID(str(value)))
    except ValueError:
        parsed = ""
    if not parsed or parsed != value:
        raise FeedInputError("invalid upstream id")
    return parsed


def folded_id(kind: str, value: Any) -> int:
    """A 64-bit id for a UUID; two ids collide with odds near 2^-64 per pair, and the
    columns holding it are only compared for equality."""
    digest = hashlib.sha256(f"linear-{kind}:".encode() + uuid.UUID(_uuid(value)).bytes).digest()
    # Zero is not an id; the one digest prefix that folds to it takes 1.
    return positive_id(int.from_bytes(digest[:8], "big") or 1)


def _whole(value: Any) -> Any:
    # GraphQL types an issue number and a priority as a Float.
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _number(value: Any) -> int:
    return positive_id(_whole(value))


def _severity(value: Any) -> str:
    # Priority 0 means none; anything outside 1..4 is unknown.
    value = _whole(value)
    return SEVERITY.get(value, "") if type(value) is int else ""


def _nodes(value: Any) -> Any:
    return value.get("nodes") if isinstance(value, dict) else None


def _display(value: Any) -> str:
    return str(value.get("displayName") or "")[:256] if isinstance(value, dict) else ""


def team_identity(repo: str, data: dict[str, Any]) -> tuple[int, str]:
    """(folded team id, team id) when the workspace and exactly one live team match."""
    workspace, key = repository(repo).split("/")
    organization = data.get("organization")
    teams = _nodes(data.get("teams"))
    team = teams[0] if isinstance(teams, list) and len(teams) == 1 else None
    if (
        not isinstance(organization, dict)
        or not isinstance(team, dict)
        or str(organization.get("urlKey") or "").lower() != workspace.lower()
        # Linear matched the key exactly (`eq`), so the answer carries the configured key.
        or str(team.get("key") or "") != key
        or team.get("archivedAt") is not None
    ):
        raise FeedInputError("team identity or visibility is unverifiable")
    team_id = _uuid(team.get("id"))
    return folded_id("team", team_id), team_id


def state_fields(data: dict[str, Any]) -> dict[str, Any]:
    state = data.get("state")
    kind = state.get("type") if isinstance(state, dict) else None
    if kind == "completed":
        closed, reason = data.get("completedAt"), "completed"
    elif kind == "canceled":
        closed, reason = data.get("canceledAt"), "not_planned"
    else:
        return dict(closed_at=EPOCH, state_reason="")
    relations = _nodes(data.get("relations"))
    if isinstance(relations, list) and any(
        isinstance(node, dict) and node.get("type") == "duplicate" for node in relations
    ):
        reason = "duplicate"
    # A closed issue without its stamp still reads as closed.
    closed_at = timestamp(closed, optional=True)
    if closed_at == EPOCH:
        closed_at = timestamp(data.get("updatedAt"))
    return dict(closed_at=closed_at, state_reason=reason)


def item_row(repo: str, data: dict[str, Any], team_id: str) -> dict[str, Any]:
    team = data.get("team")
    if not isinstance(team, dict) or team.get("id") != team_id:
        raise FeedInputError("issue team does not match the configured team")
    workspace, key = repository(repo).split("/")
    number = _number(data.get("number"))
    row = {name: column_default(family) for name, family in COLUMNS_READ["github_issues"].items()}
    source_id = f"{repo}#{number}"
    # the issue's own id, which a move to another team keeps while its identifier changes
    upstream_id = str(data.get("id") or "")[:128]
    assignee = _display(data.get("assignee"))
    # A trashed issue keeps its number and state, nothing it said: its copy follows the trash.
    said = not data.get("trashed")
    row.update(
        id=item_id("issue", upstream_id or source_id),
        upstream_id=upstream_id,
        source_id=source_id,
        number=number,
        # Built from the configured names; a response URL is never followed or stored.
        # The workspace matches ignoring case; Linear's own links spell it in lower case.
        url=f"https://linear.app/{workspace.lower()}/issue/{key}-{number}",
        title=str(data.get("title") or "")[:1024] if said else "",
        body=str(data.get("description") or "")[:65536] if said else "",
        author=_display(data.get("creator")) if said else "",
        labels=names(_nodes(data.get("labels")), "name") if said else [],
        assignees=[assignee] if assignee and said else [],
        severity_level=_severity(data.get("priority")),
        created_at=timestamp(data.get("createdAt")),
        updated_at=timestamp(data.get("updatedAt")),
        has_test=None,
        **state_fields(data),
    )
    return row


def comment_row(data: dict[str, Any], team_id: str) -> dict[str, Any]:
    issue = data.get("issue")
    team = issue.get("team") if isinstance(issue, dict) else None
    if not isinstance(issue, dict) or not isinstance(team, dict) or team.get("id") != team_id:
        raise FeedInputError("comment parent does not match the configured team")
    # A comment archived on its own, or before its issue was, was deleted; one archived
    # with its issue was not. A deleted comment, or one on a trashed issue, keeps its id
    # and loses its text.
    archived, with_issue = data.get("archivedAt"), issue.get("archivedAt")
    deleted = bool(archived) and (not with_issue or timestamp(archived) < timestamp(with_issue))
    said = not deleted and not issue.get("trashed")
    return dict(
        comment_id=folded_id("comment", data.get("id")),
        item_number=_number(issue.get("number")),
        review=0,
        body=str(data.get("body") or "")[:65536] if said else "",
        author=_display(data.get("user")) if said else "",
        created_at=timestamp(data.get("createdAt")),
        updated_at=timestamp(data.get("updatedAt")),
    )


def _checked(state: Any) -> dict[str, str]:
    if not isinstance(state, dict) or set(state) not in _STATE_KEYS:
        raise FeedInputError("invalid Linear feed cursor")
    return state


def window(state: Any) -> tuple[datetime, datetime]:
    """The inclusive `updatedAt` bounds of the next scan."""
    if state is None:
        return EPOCH, FAR_FUTURE
    state = _checked(state)
    until = timestamp(state["until"]) if "until" in state else FAR_FUTURE
    return timestamp(state["since"]), until


def next_window(
    state: Any, items: list[dict[str, Any]], *, complete: bool
) -> dict[str, str] | None:
    """The stream's state after a newest-first scan of `window(state)`; None keeps it.

    A spent page budget narrows `until` to the lowest stamp read, replayed inclusively,
    and remembers in `next` where to resume once that backfill completes.
    """
    since, until = window(state)
    stamps = [timestamp(item.get("updatedAt")) for item in items]
    if any(later > earlier for earlier, later in zip(stamps, stamps[1:], strict=False)):
        raise FeedInputError("Linear scan is not ordered newest first")
    if any(not since <= stamp <= until for stamp in stamps):
        raise FeedInputError("Linear scan returned a row outside its window")
    backfill = state is not None and "until" in state
    if complete and backfill:
        return {"since": state["next"]}
    if not stamps:
        return None
    if complete:
        return {"since": max(stamps).isoformat()}
    lowest = min(stamps)
    if backfill and lowest == until:
        raise FeedCapacityError("timestamp boundary exceeds the page budget; increase max-pages")
    return {
        "since": since.isoformat(),
        "until": lowest.isoformat(),
        "next": state["next"] if backfill else max(stamps).isoformat(),
    }
