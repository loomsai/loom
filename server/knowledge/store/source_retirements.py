"""Source-id retirement queue under each source's home, in the erased sync-state table.

A source's home is where its copies live: its namespace's mirror, or for a source
assigned to a worker subject the namespace itself. Under the Postgres authority the queue
is loom.knowledge_source_retirements (`pg_source_retirements`): each function below
branches there once, and the ClickHouse rows the first boot copied stay where they were.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from server.core import ch_params, pg
from server.core.ch import decision_reads
from server.core.naming import is_mirror_name
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, valid_name
from server.knowledge.store import pg_source_retirements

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
# An assigned source's `access` was switched: the row stays active, the copies at its
# previous home go, and its next turn sends every document again to the new one.
ACCESS_CHANGED = "access_changed"
# Never queued: the reason a worker commit's observations (`gone`, `denied`, a whole
# listing's `absent`) give the retirement of copies they name.
REPORTED = "reported"
# Never queued: the reason of a retirement an exclusion list makes (`knowledge.source.exclude`,
# or a claim that finds an excluded copy), as its audit row says.
EXCLUDED = "excluded"
# Never queued: the reason a worker's put gives the retirement of a copy whose new version
# a person erasure's keep-out holds.
KEPT_OUT = "kept_out"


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


def check(item: Retirement) -> None:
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
    check(item)
    return dataclasses.replace(item, kind=detail["kind"])


async def write(item: Retirement, *, pending: bool, ch: _CHClient | None = None) -> None:
    """A full version row; the source lease serializes enqueue and completion. Under the
    Postgres authority a pending entry is upserted and a finished one deleted."""
    check(item)
    if pg.enabled():
        if pending:
            await pg_source_retirements.put(item)
        else:
            await pg_source_retirements.finish(item)
        return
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
    """Global worker discovery, ordered by registration id and org, never file data. A
    decision statement: a short page leaves a retired copy served."""
    if pg.enabled():
        return await pg_source_retirements.page(PREFIX, after, PAGE_SIZE)
    with decision_reads():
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
    """Whether the retirement still waits: a decision statement, as `page` is."""
    if pg.enabled():
        return await pg_source_retirements.pending(item)
    with decision_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT state_value FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND state_key = {key:String} LIMIT 1",
            params={"org": item.org, "ns": item.home, "key": item.key},
        )
    return bool(row and row["state_value"] == "pending")


async def switched_in(
    org: str, namespaces: list[str], *, limit: int, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """`(namespace, source id)` of each pending entry of `org` filed under one of
    `namespaces` itself for a switch of who reads (`ACCESS_CHANGED`): the copies a switch
    to `access: mirrored` left in the namespace, whatever the source's row says now.
    `limit` at most, on the sorting key prefix `(org, namespace)`: a decision statement, as
    `pending` is, one for the names one parameter carries and one more for each further
    such list."""
    if not namespaces:
        return set()
    if pg.enabled():
        return await pg_source_retirements.switched_in(org, namespaces, limit=limit)
    client = ch or _default_client()
    found: set[tuple[str, str]] = set()
    with decision_reads():
        for names in ch_params.chunks(namespaces):
            rows = await client.query_all(
                f"SELECT namespace, state_key FROM {TABLE} FINAL WHERE org = {{org:String}} "
                "AND namespace IN {names:Array(String)} AND startsWith(state_key, {prefix:String}) "
                "AND state_value = 'pending' AND JSONExtractString(detail, 'reason') = "
                "{reason:String} LIMIT {limit:UInt32}",
                params={
                    "org": org,
                    "names": names,
                    "prefix": PREFIX,
                    "reason": ACCESS_CHANGED,
                    "limit": limit - len(found),
                },
            )
            found |= {(str(r["namespace"]), str(r["state_key"]).removeprefix(PREFIX)) for r in rows}
            if len(found) >= limit:
                break
    return found
