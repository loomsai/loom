"""The ClickHouse reads that copy the document sources' sync rows (`knowledge_source:<name>`
rows of `loom.code_index_state`) into Postgres before a process serves in Postgres mode
(`server/knowledge/app/source_states_boot.py`).

Each read is sequentially consistent: the copy runs once, and a replica that lacks the
last inserts would copy an older version of a row, which the copy's `done` then keeps.
In Postgres mode no build writes those rows, so the copy reads them frozen.

ClickHouse's key analysis skips a tuple comparison, so each bound of a range is spelled
out column by column, and each read covers its page's range of the sorting key rather
than the whole table."""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.sources import STATE_KEY_PREFIX
from server.knowledge.store.sources import STATE_TABLE, TABLE

# Rows and detail bytes one page of the copy reads and commits; a larger row is a page
# alone.
PAGE_ROWS = 500  # not a setting: a bound on one statement and one transaction
PAGE_BYTES = 16 * 1024 * 1024  # not a setting: as above


class StateKey(NamedTuple):
    """A sync row's key, and the length of its detail."""

    org: str
    namespace: str
    state_key: str
    size: int


class Registered(NamedTuple):
    """A source name's latest registry row: its id and when it was created."""

    source_id: str
    created_at: datetime


async def page_keys(after: tuple[str, str, str], *, ch: _CHClient | None = None) -> list[StateKey]:
    """The next sync row keys past `after` (org, namespace, state_key), up to PAGE_ROWS, in
    key order, each with its detail's length. The read skips FINAL, so its LIMIT stops it
    once a page's rows are read; a key whose versions are not merged yet counts once, at
    the longest detail the read saw."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT org, namespace, state_key, length(detail) AS size "
            f"FROM {STATE_TABLE} "
            "WHERE startsWith(state_key, {prefix:String}) "
            "AND (org > {org:String} OR (org = {org:String} AND (namespace > {ns:String} "
            "OR (namespace = {ns:String} AND state_key > {key:String})))) "
            f"ORDER BY org, namespace, state_key LIMIT {PAGE_ROWS}",
            params={"prefix": STATE_KEY_PREFIX, "org": after[0], "ns": after[1], "key": after[2]},
        )
    sizes: dict[tuple[str, str, str], int] = {}
    for r in rows:
        key = (str(r["org"]), str(r["namespace"]), str(r["state_key"]))
        sizes[key] = max(sizes.get(key, 0), int(r["size"]))
    return [StateKey(*key, size) for key, size in sizes.items()]


def page_of(keys: list[StateKey]) -> list[StateKey]:
    """The keys of `keys` one page copies: up to PAGE_BYTES of detail, the first at least."""
    page: list[StateKey] = []
    size = 0
    for key in keys:
        if page and size + key.size > PAGE_BYTES:
            break
        page.append(key)
        size += key.size
    return page


async def page_rows(
    first: StateKey, last: StateKey, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The sync rows from `first` to `last`, in key order: state_key, state_value, detail
    and updated_at with the key's org and namespace."""
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            "SELECT org, namespace, state_key, state_value, detail, updated_at "
            f"FROM {STATE_TABLE} FINAL "
            "WHERE startsWith(state_key, {prefix:String}) "
            "AND (org > {o1:String} OR (org = {o1:String} AND (namespace > {n1:String} "
            "OR (namespace = {n1:String} AND state_key >= {k1:String})))) "
            "AND (org < {o2:String} OR (org = {o2:String} AND (namespace < {n2:String} "
            "OR (namespace = {n2:String} AND state_key <= {k2:String})))) "
            "ORDER BY org, namespace, state_key",
            params={
                "prefix": STATE_KEY_PREFIX,
                "o1": first.org,
                "n1": first.namespace,
                "k1": first.state_key,
                "o2": last.org,
                "n2": last.namespace,
                "k2": last.state_key,
            },
        )


async def registered(
    first: StateKey, last: StateKey, *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], Registered]:
    """Each source name's latest registry row, active or not, in the namespaces from
    `first`'s to `last`'s, by (org, namespace, name): a read of that range of the
    registry's sorting key `(org, namespace, name)`."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT org, namespace, name, toString(source_id) AS source_id, created_at "
            f"FROM {TABLE} FINAL "
            "WHERE (org > {o1:String} OR (org = {o1:String} AND namespace >= {n1:String})) "
            "AND (org < {o2:String} OR (org = {o2:String} AND namespace <= {n2:String}))",
            params={"o1": first.org, "n1": first.namespace, "o2": last.org, "n2": last.namespace},
        )
    return {
        (str(r["org"]), str(r["namespace"]), str(r["name"])): Registered(
            str(r["source_id"]), r["created_at"]
        )
        for r in rows
    }


__all__ = [
    "PAGE_BYTES",
    "PAGE_ROWS",
    "Registered",
    "StateKey",
    "page_keys",
    "page_of",
    "page_rows",
    "registered",
]
