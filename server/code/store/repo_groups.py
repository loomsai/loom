"""SQL for `loom.code_repo_groups`, the repository groups of each org.

The table is a ReplacingMergeTree by `version`: every write carries every column and a
delete is a version with `is_deleted = 1`. Every statement leads with `org`, the first
column of the key, and an org holds at most `MAX_GROUPS_PER_ORG` live groups, so a read
of an org's list is one short key range.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from server.code.domain.repo_groups import MAX_GROUPS_PER_ORG, GroupRecord
from server.core import governance_journal
from server.core.repo_base import _CHClient, _default_client

GROUP_COLS = "org, repo_group, members, description, created_at, updated_at, is_deleted, version"
_INSERT_SETTINGS: dict[str, Any] = {"async_insert": 0, "wait_for_async_insert": 1}
# A write reads the row it replaces as it is now, whichever replica took the last write.
_FRESH: dict[str, Any] = {"select_sequential_consistency": 1}


def _record(row: dict[str, Any]) -> GroupRecord:
    return GroupRecord(
        org=str(row["org"]),
        repo_group=str(row["repo_group"]),
        members=tuple(str(m) for m in row["members"]),
        description=str(row.get("description") or ""),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        is_deleted=bool(row.get("is_deleted")),
        version=int(row["version"]),
    )


async def groups_of_org(
    org: str, *, fresh: bool = False, ch: _CHClient | None = None
) -> list[GroupRecord]:
    """The org's live groups by name, at most one more than `MAX_GROUPS_PER_ORG` so a
    caller can tell the cap is reached. `fresh` reads every replica's last write."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT {GROUP_COLS} FROM loom.code_repo_groups FINAL "
        "WHERE org = {org:String} AND is_deleted = 0 "
        "ORDER BY repo_group LIMIT {limit:UInt32}",
        {"org": org, "limit": MAX_GROUPS_PER_ORG + 1},
        settings=dict(_FRESH) if fresh else None,
    )
    return [_record(r) for r in rows]


async def fetch_group(org: str, name: str, *, ch: _CHClient | None = None) -> GroupRecord | None:
    """The group's newest version, a deleted one included so the next version continues
    from it; None when the name was never written."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT {GROUP_COLS} FROM loom.code_repo_groups FINAL "
        "WHERE org = {org:String} AND repo_group = {name:String} LIMIT 1",
        {"org": org, "name": name},
        settings=dict(_FRESH),
    )
    return _record(rows[0]) if rows else None


async def write_group(rec: GroupRecord, *, base_version: int, ch: _CHClient | None = None) -> None:
    """Insert one version row. The deduplication token makes a write whose claim ran out
    land at most once per base version (the table keeps
    `non_replicated_deduplication_window = 1000`)."""
    ch = ch or _default_client()
    row = dataclasses.asdict(rec) | {
        "members": list(rec.members),
        "is_deleted": int(rec.is_deleted),
    }
    token = f"code.repo_group:{rec.org}:{rec.repo_group}:{base_version}"
    await governance_journal.governed_write(
        "loom.code_repo_groups",
        [row],
        lambda: ch.insert(
            "loom.code_repo_groups",
            [row],
            settings={**_INSERT_SETTINGS, "insert_deduplication_token": token},
        ),
    )
