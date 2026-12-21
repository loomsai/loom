"""Which instance transfers a reconcile after a Postgres restore ends.

Under the Postgres authority a transfer is a job in Postgres
(`server/identity/store/pg_transfers.py`), and the orgs it names are rows of
`loom.instance_transfer_orgs` in ClickHouse, which an erasure of an org finds the transfer
by and deletes once it ended it. After a Postgres restore that index is the record that
decides: a job that names an org the index holds no row of that transfer for is ended
(`end_instance_transfers` in server/erasure/store/steps_ledgers.py). A job the index names
for each of its orgs, and a job that names no org, is left as it is.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from server.identity.domain.instance_map import MapError, load_map, named_orgs
from server.identity.store import instance_transfers as store
from server.identity.store import pg_transfers

_PAGE = 100  # not a setting: a platform admin's transfers are few


@dataclass
class Unindexed:
    """The ids of the transfers to end, and of those among them whose stored map no longer
    parses."""

    ids: list[str] = field(default_factory=list)
    unparsed: list[str] = field(default_factory=list)


def named(row: dict[str, Any]) -> list[str]:
    """The orgs a transfer's job names: its `orgs`, and for an import those its map names
    with them (`named_orgs`). A job with no map names its `orgs` alone. MapError when the
    stored map no longer parses. It reads up to every character of the map: callers run it
    off the event loop."""
    if not row["map_yaml"]:
        return list(row["orgs"])
    return named_orgs(row["orgs"], load_map(row["map_yaml"]))


async def unindexed(ch: Any) -> Unindexed:
    """Every transfer job that names an org the org index holds no row of that transfer
    for, deleted jobs included, a page at a time in id order. A job whose map no longer
    parses names orgs nothing can tell: it is one of them, and listed apart. Its caller
    runs it under the Postgres authority alone, where a transfer is a job."""
    found = Unindexed()
    after = ""
    while rows := await pg_transfers.page(after, _PAGE):
        indexed = await store.indexed_orgs([r["id"] for r in rows], ch=ch)
        for row in rows:
            try:
                orgs = await asyncio.to_thread(named, row)
            except MapError:
                found.unparsed.append(row["id"])
                found.ids.append(row["id"])
                continue
            if set(orgs) - indexed.get(row["id"], set()):
                found.ids.append(row["id"])
        after = rows[-1]["id"]
    return found
