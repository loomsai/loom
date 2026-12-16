"""Source-id retirement queue under each source's home, in the erased sync-state table.

A source's home is where its copies live: its namespace's mirror, or for a source
assigned to a worker subject the namespace itself.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from server.core.naming import is_mirror_name
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, valid_name

TABLE = "loom.code_index_state"
PREFIX = "knowledge_source_retire:"
PAGE_SIZE = 40  # not a setting: bounded queue discovery
_ID_FORM = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# Why an entry was queued: the source was removed, or its namespace went away.
REMOVED = "removed"
# The upstream revoked the connection's access: the source's row stays active and its
# copies go.
REVOKED = "revoked"
# Nobody verified an assigned source's connection within the copy age bound: the row
# stays active, its copies go and its worker's next turn imports them again.
EXPIRED = "expired"
# Never queued: the reason a worker commit's observations (`gone`, `denied`, a whole
# listing's `absent`) give the retirement of copies they name.
REPORTED = "reported"


@dataclass(frozen=True)
class Retirement:
    org: str
    namespace: str
    name: str
    source_id: str
    kind: str
    # Where the copies live: a mirror, or the namespace itself (`assigned`).
    home: str
    reason: str = REMOVED
    # When the entry was queued, ISO UTC; an assigned source's entry is cleared by age.
    queued_at: str = ""

    @property
    def key(self) -> str:
        return PREFIX + self.source_id

    @property
    def assigned(self) -> bool:
        """Whether the copies live in the namespace itself, at the source's own
        addresses (`assigned_prefix`), as an assigned source's do."""
        return self.home == self.namespace

    def source(self) -> KnowledgeSource:
        """Only identity and ownership of a mirrored source: cleanup never opens a
        credential."""
        return KnowledgeSource(
            org=self.org,
            namespace=self.namespace,
            name=self.name,
            source_id=self.source_id,
            kind=self.kind,
            mirror=self.home,
            access=MIRRORED_ACCESS,
            active=False,
            pending_delete=True,
        )


def _check(item: Retirement) -> None:
    """ValueError unless the entry names a source id, a namespace that is no mirror, and
    as its home a mirror or that namespace, the latter with the time it was queued."""
    if (
        str(UUID(item.source_id)) != item.source_id
        or not item.namespace
        or is_mirror_name(item.namespace)
        or not (is_mirror_name(item.home) or item.assigned)
    ):
        raise ValueError("SYNC_FAILED")
    if item.assigned:
        try:
            aware = datetime.fromisoformat(item.queued_at).tzinfo is not None
        except ValueError:
            aware = False
        if not aware:
            raise ValueError("SYNC_FAILED")


def from_row(row: dict[str, Any]) -> Retirement:
    detail = json.loads(row["detail"])
    item = Retirement(
        org=row["org"],
        namespace=detail["namespace"],
        name=detail["name"],
        source_id=str(detail["source_id"]),
        kind="",  # read once the row is accepted: a refused row need not state it
        home=row["namespace"],
        # An entry the previous build queued states neither.
        reason=str(detail.get("reason") or REMOVED),
        queued_at=str(detail.get("queued_at") or ""),
    )
    if row["state_key"] != item.key or not valid_name(item.name):
        raise ValueError("SYNC_FAILED")
    _check(item)
    return dataclasses.replace(item, kind=detail["kind"])


async def write(item: Retirement, *, pending: bool, ch: _CHClient | None = None) -> None:
    """A full version row; the source lease serializes enqueue and completion."""
    _check(item)
    await (ch or _default_client()).insert(
        TABLE,
        [
            {
                "org": item.org,
                "namespace": item.home,
                "state_key": item.key,
                "state_value": "pending" if pending else "",
                "detail": json.dumps(
                    {
                        "namespace": item.namespace,
                        "name": item.name,
                        "source_id": item.source_id,
                        "kind": item.kind,
                        "reason": item.reason,
                        "queued_at": item.queued_at,
                    },
                    sort_keys=True,
                )
                if pending
                else "",
            }
        ],
    )


async def page(after: tuple[str, str], *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """Global worker discovery, ordered by registration id and org, never file data."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, state_key, detail, hex(SHA256(org)) AS org_cursor "
        f"FROM {TABLE} FINAL "
        "WHERE startsWith(state_key, {prefix:String}) AND state_value = 'pending' "
        "AND match(state_key, {key_form:String}) "
        "AND (state_key, org_cursor) > ({key:String}, {org_hash:String}) "
        f"ORDER BY state_key, org_cursor LIMIT {PAGE_SIZE}",
        params={
            "prefix": PREFIX,
            "key_form": f"^{PREFIX}{_ID_FORM}$",
            "key": after[0],
            "org_hash": after[1],
        },
    )
    return [dict(r) for r in rows]


async def pending(item: Retirement, *, ch: _CHClient | None = None) -> bool:
    row = await (ch or _default_client()).query_one(
        f"SELECT state_value FROM {TABLE} FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String} AND state_key = {key:String} LIMIT 1",
        params={"org": item.org, "ns": item.home, "key": item.key},
    )
    return bool(row and row["state_value"] == "pending")
