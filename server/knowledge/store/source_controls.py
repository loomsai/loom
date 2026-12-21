"""A source's retention controls, the changes that delete its stored documents, and the
items its sync kept out after reading them (`loom.knowledge_source_controls`,
`loom.knowledge_source_changes`, `loom.knowledge_source_kept_items`;
docs/architecture/source-governance.md). Every write of controls or changes runs under
the namespace's sources lease and passes a version past the key's newest row; kept items
take the column default (one writer per key)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import ch_params
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import utc_now
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.knowledge.domain.source_controls import Change, Controls, utc_instant
from server.knowledge.domain.sources import KnowledgeSource

TABLE_CONTROLS = "loom.knowledge_source_controls"
TABLE_CHANGES = "loom.knowledge_source_changes"
TABLE_KEPT = "loom.knowledge_source_kept_items"
KEPT_ITEMS_READ = 100_000  # not a setting: twice the default per-source document bound
_CHANGES_READ = 10_000  # not a setting: a bound on one statement
_FLEET_READ = 100_000  # not a setting: one row per source or change of the deployment
_CHANGE_COLUMNS = (
    "source_name, toString(source_id) AS source_id, change_id, cause, rule_id, state, "
    "deletes_at, documents, by_type, previous, next, confirmed_by, created_at, changed_at, "
    "reason, requester, version"
)
NIL_SOURCE_ID = "00000000-0000-0000-0000-000000000000"


_CONTROLS_COLUMNS = (
    "source_name, toString(source_id) AS source_id, retention_days, retention_scope, "
    "follow_store, recording_links, optout_reaction, secret_policy, secret_allow_patterns, "
    "updated_by, updated_at, version"
)


async def read_controls(
    org: str, namespace: str, names: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """{name: row} of the sources among `names` that have a controls row."""
    client = ch or _default_client()
    out: dict[str, dict[str, Any]] = {}
    for part in ch_params.chunks(sorted(set(names))):
        rows = await client.query_all(
            f"SELECT {_CONTROLS_COLUMNS} FROM {TABLE_CONTROLS} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_name IN {names:Array(String)} LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "names": part, "limit": len(part)},
        )
        out.update((str(r["source_name"]), dict(r)) for r in rows)
    return out


async def read_controls_across(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], dict[str, Any]]:
    """{(namespace, name): row} of the sources among `keys` that have a controls row, over
    any number of namespaces: one statement for each list of keys a parameter carries."""
    client = ch or _default_client()
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await client.query_all(
            f"SELECT namespace, {_CONTROLS_COLUMNS} FROM {TABLE_CONTROLS} FINAL "
            "WHERE org = {org:String} "
            "AND (namespace, source_name) IN {keys:Array(Tuple(String, String))} "
            "LIMIT {limit:UInt32}",
            params={"org": org, "keys": part, "limit": len(part)},
        )
        out.update(((str(r["namespace"]), str(r["source_name"])), dict(r)) for r in rows)
    return out


def controls_row(
    src: KnowledgeSource, controls: Controls, raw_scope: str, *, actor: str, version: int
) -> dict[str, Any]:
    """Every column (FINAL serves the newest row whole); `retention_scope` stores the scope
    a call sent, never the kind's default."""
    return {
        "org": src.org,
        "namespace": src.namespace,
        "source_name": src.name,
        "source_id": controls.source_id or NIL_SOURCE_ID,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "retention_days": controls.retention_days,
        "retention_scope": raw_scope,
        "follow_store": int(controls.follow_store),
        "recording_links": int(controls.recording_links),
        "optout_reaction": controls.optout_reaction,
        "secret_policy": controls.secret_policy,
        "secret_allow_patterns": list(controls.secret_allow_patterns),
        "updated_by": actor,
        "updated_at": utc_now(),
        "version": version,
    }


async def insert_controls(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """The caller holds the sources lease and gave each row its version."""
    if rows:
        await (ch or _default_client()).insert(TABLE_CONTROLS, list(rows))


async def controls_next_version(
    org: str, namespace: str, name: str = "", *, ch: _CHClient | None = None
) -> int:
    """A version past the newest controls row of the source, or of every source of the
    namespace when `name` is ''."""
    key = {"org": org, "namespace": namespace, **({"source_name": name} if name else {})}
    return await next_version(ch or _default_client(), TABLE_CONTROLS, key)


async def controls_version(
    org: str, namespace: str, name: str, *, ch: _CHClient | None = None
) -> int:
    """The newest version of the source's controls rows (0 with none): one point read.
    Every writer passes next_version, so it moves with the row."""
    row = await (ch or _default_client()).query_one(
        f"SELECT max(version) AS v FROM {TABLE_CONTROLS} "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_name = {name:String}",
        params={"org": org, "ns": namespace, "name": name},
    )
    return int((row or {}).get("v") or 0)


async def read_changes(
    org: str,
    namespace: str,
    names: Sequence[str],
    *,
    states: Sequence[str],
    since: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The change rows of the sources among `names` in `states`, the oldest `deletes_at`
    first; with `since`, applied changes only if changed at or after it (a pending one
    always: an outage must not hide one)."""
    client = ch or _default_client()
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(names))):
        rows = await client.query_all(
            f"SELECT {_CHANGE_COLUMNS} FROM {TABLE_CHANGES} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_name IN {names:Array(String)} AND state IN {states:Array(String)} "
            "AND (state != 'applied' OR {since:Nullable(DateTime64(3, 'UTC'))} IS NULL "
            "OR changed_at >= {since:Nullable(DateTime64(3, 'UTC'))}) "
            f"ORDER BY source_name, deletes_at, change_id LIMIT {_CHANGES_READ}",
            params={
                "org": org,
                "ns": namespace,
                "names": part,
                "states": list(states),
                "since": since,
            },
        )
        out += [dict(r) for r in rows]
    return out


async def removal_change_of(
    org: str, namespace: str, name: str, source_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The change row a removal of the source id with its documents wrote (cause
    `source_removed`), read on the primary; None when the removal kept its documents, or
    was recorded by a build before the cause. One keyed statement, and a decision one: a
    row missed retires restorably the copies of a removal for good."""
    # toString: in WHERE, `source_id` names the select list's String alias of the column.
    with sequential_reads(), decision_reads():  # written just before the retired row read
        return await (ch or _default_client()).query_one(
            f"SELECT {_CHANGE_COLUMNS} FROM {TABLE_CHANGES} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_name = {name:String} AND toString(source_id) = {source_id:String} "
            "AND cause = 'source_removed' ORDER BY changed_at DESC LIMIT 1",
            params={"org": org, "ns": namespace, "name": name, "source_id": source_id},
        )


def change_row(src: KnowledgeSource, change: Change, *, version: int) -> dict[str, Any]:
    return {
        "org": src.org,
        "namespace": src.namespace,
        "source_name": src.name,
        "source_id": change.source_id or NIL_SOURCE_ID,
        "change_id": change.change_id,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "cause": change.cause,
        "rule_id": change.rule_id,
        "state": change.state,
        "deletes_at": change.deletes_at,
        "documents": change.documents,
        "by_type": json.dumps(dict(change.by_type), sort_keys=True),
        "previous": json.dumps(dict(change.previous), sort_keys=True),
        "next": json.dumps(dict(change.next), sort_keys=True),
        "confirmed_by": change.confirmed_by,
        "created_at": change.created_at,
        "changed_at": change.changed_at,
        "reason": change.reason,
        "requester": change.requester,
        "version": version,
    }


async def insert_changes(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    if rows:
        await (ch or _default_client()).insert(TABLE_CHANGES, list(rows))


async def change_next_version(
    org: str, namespace: str, name: str = "", change_id: str = "", *, ch: _CHClient | None = None
) -> int:
    """A version past the newest row of the change, or of every change of the namespace
    when `name` is ''."""
    key = {"org": org, "namespace": namespace}
    if name:
        key |= {"source_name": name, "change_id": change_id}
    return await next_version(ch or _default_client(), TABLE_CHANGES, key)


async def next_change_no(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """1 + the largest `n` of the namespace's `pc_<n>` ids, over every source: change ids
    are unique in the namespace and never reused. The maximum over every version is the
    same, so no FINAL."""
    row = await (ch or _default_client()).query_one(
        "SELECT max(toUInt32OrZero(substring(change_id, 4))) AS n "
        f"FROM {TABLE_CHANGES} WHERE org = {{org:String}} AND namespace = {{ns:String}}",
        params={"org": org, "ns": namespace},
    )
    return int((row or {}).get("n") or 0) + 1


async def delete_namespaces(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Every controls, change and kept-item row of `namespaces`: the erasure step's alone,
    which waits for the delete; no request does."""
    client = ch or _default_client()
    for table in (TABLE_CONTROLS, TABLE_CHANGES, TABLE_KEPT):
        await client.execute(
            f"DELETE FROM {table} "
            "WHERE org = {org:String} AND namespace IN {namespaces:Array(String)} "
            "SETTINGS lightweight_deletes_sync = 2",
            params={"org": org, "namespaces": sorted(set(namespaces))},
        )


async def read_kept_items(
    org: str,
    namespace: str,
    name: str,
    source_id: str,
    *,
    since: datetime | None = None,
    ch: _CHClient | None = None,
) -> dict[str, tuple[datetime, str]]:
    """{item_id: (item_time, reason)} the live source id kept out after reading them, the
    newest KEPT_ITEMS_READ; `since`: item times at or after it."""
    rows = await (ch or _default_client()).query_all(
        "SELECT item_id, item_time, reason "
        f"FROM {TABLE_KEPT} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_name = {name:String} "
        "AND source_id = {source_id:UUID} "
        "AND ({since:Nullable(DateTime64(3, 'UTC'))} IS NULL "
        "OR item_time >= {since:Nullable(DateTime64(3, 'UTC'))}) "
        f"ORDER BY recorded_at DESC LIMIT {KEPT_ITEMS_READ}",
        params={"org": org, "ns": namespace, "name": name, "source_id": source_id, "since": since},
    )
    return {
        str(r["item_id"]): (utc_instant(r["item_time"]), str(r["reason"]))
        for r in rows
        if isinstance(r.get("item_time"), datetime)
    }


def kept_item_row(
    src: KnowledgeSource, item_id: str, item_time: datetime, reason: str
) -> dict[str, Any]:
    return {
        "org": src.org,
        "namespace": src.namespace,
        "source_name": src.name,
        "source_id": src.source_id,
        "item_id": item_id,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "item_time": utc_instant(item_time),
        "reason": reason,
    }


async def insert_kept_items(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One insert a turn; the version is the column default; no lease."""
    if rows:
        await (ch or _default_client()).insert(TABLE_KEPT, list(rows))


async def controls_in_force(*, ch: _CHClient | None = None) -> set[tuple[str, str, str, str]]:
    """(org, namespace, name, source_id) of every source whose controls can delete: one
    keys-only statement over the deployment."""
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, source_name, toString(source_id) AS source_id "
        f"FROM {TABLE_CONTROLS} FINAL WHERE retention_days > 0 OR follow_store = 1 "
        f"LIMIT {_FLEET_READ}"
    )
    return {_key(r) for r in rows}


async def following_sources(*, ch: _CHClient | None = None) -> set[tuple[str, str, str, str]]:
    """(org, namespace, name, source_id) of every source whose controls follow the store:
    one keys-only statement over the deployment."""
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, source_name, toString(source_id) AS source_id "
        f"FROM {TABLE_CONTROLS} FINAL WHERE follow_store = 1 LIMIT {_FLEET_READ}"
    )
    return {_key(r) for r in rows}


async def due_changes(
    *, now: datetime, ch: _CHClient | None = None
) -> set[tuple[str, str, str, str]]:
    """(org, namespace, name, source_id) of every source with a pending change whose hour
    has passed: one keys-only statement over the deployment."""
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, source_name, toString(source_id) AS source_id "
        f"FROM {TABLE_CHANGES} FINAL "
        "WHERE state = 'pending' AND deletes_at <= {now:DateTime64(3, 'UTC')} "
        f"LIMIT {_FLEET_READ}",
        params={"now": now},
    )
    return {_key(r) for r in rows}


def _key(r: dict[str, Any]) -> tuple[str, str, str, str]:
    return (str(r["org"]), str(r["namespace"]), str(r["source_name"]), str(r["source_id"]))
