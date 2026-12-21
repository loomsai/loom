"""A served source's exclusion rules (`loom.knowledge_source_rules`;
docs/architecture/source-governance.md). Every write runs under the namespace's sources
lease and passes a version past the key's newest row; a removal writes the row again with
`state = 'removed'` and its value, keys and note blanked."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import ch_params, governance_journal
from server.core.datetimes import utc_now
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.knowledge.domain.source_controls import utc_instant
from server.knowledge.domain.source_profile import PROFILE_RULE_KINDS
from server.knowledge.domain.source_rules import MAX_RULES, Rule
from server.knowledge.domain.sources import KnowledgeSource

TABLE = "loom.knowledge_source_rules"
NIL_SOURCE_ID = "00000000-0000-0000-0000-000000000000"
# Counts exclusion rules only: a `with_profile` read also returns profile rows, which no
# cap bounds.
_READ = 10_000  # not a setting: MAX_RULES per source, so 100 sources a statement
_FLEET_READ = 100_000  # not a setting: one row per ruled source of the deployment
_COLUMNS = (
    "source_name, rule_id, toString(source_id) AS source_id, kind, value, match_keys, note, "
    "state, created_by, created_at, reason, requester, version"
)
# Profile rows share the table and never exclude an item: every exclusion reader skips
# them here, so they neither use up a read limit nor move the rules version.
_NOT_PROFILE = "kind NOT IN {profile_kinds:Array(String)}"
_PROFILE_PARAMS = {"profile_kinds": list(PROFILE_RULE_KINDS)}


async def read_active(
    org: str,
    namespace: str,
    names: Sequence[str],
    *,
    with_profile: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The active exclusion rule rows of the sources among `names`, every column a rule
    needs and the version it was read at. `with_profile` adds the profile rows: a
    removed source's are blanked with its rules."""
    client = ch or _default_client()
    kind_filter, filter_params = (
        ("", {}) if with_profile else (f" AND {_NOT_PROFILE}", _PROFILE_PARAMS)
    )
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(names))):
        rows = await client.query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            f"AND source_name IN {{names:Array(String)}} AND state = 'active'{kind_filter} "
            f"ORDER BY source_name, rule_id LIMIT {_READ}",
            params={"org": org, "ns": namespace, "names": part, **filter_params},
        )
        out += [dict(r) for r in rows]
    return out


async def active_rule_ids(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str, str, str]]:
    """(namespace, name, source_id, rule_id) of the active exclusion rules of the sources
    among `keys` (namespace, name), over any number of namespaces: one keys-only statement
    for each list of keys a parameter carries."""
    client = ch or _default_client()
    out: set[tuple[str, str, str, str]] = set()
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await client.query_all(
            "SELECT namespace, source_name, toString(source_id) AS source_id, rule_id "
            f"FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND (namespace, source_name) IN {keys:Array(Tuple(String, String))} "
            f"AND state = 'active' AND {_NOT_PROFILE} LIMIT {{limit:UInt32}}",
            params={"org": org, "keys": part, "limit": len(part) * MAX_RULES, **_PROFILE_PARAMS},
        )
        out |= {
            (str(r["namespace"]), str(r["source_name"]), str(r["source_id"]), str(r["rule_id"]))
            for r in rows
        }
    return out


async def rules_version(org: str, namespace: str, name: str, *, ch: _CHClient | None = None) -> int:
    """The newest version of the source's exclusion rule rows (0 with none): one point
    read. No FINAL: every add, removal or blanking writes a version past the key's newest,
    so the maximum moves whenever the source's rules do, and a merge never drops the
    newest. A profile row's write does not move it; a rule id keeps its kind, so the
    filter needs no FINAL either."""
    row = await (ch or _default_client()).query_one(
        f"SELECT max(version) AS v FROM {TABLE} "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_name = {name:String} "
        f"AND {_NOT_PROFILE}",
        params={"org": org, "ns": namespace, "name": name, **_PROFILE_PARAMS},
    )
    return int((row or {}).get("v") or 0)


async def ruled_sources(*, ch: _CHClient | None = None) -> set[tuple[str, str, str, str]]:
    """(org, namespace, name, source_id) of every source with an active exclusion rule:
    one keys-only statement over the deployment. A source with profile rows alone is not
    ruled."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT org, namespace, source_name, toString(source_id) AS source_id "
        f"FROM {TABLE} FINAL WHERE state = 'active' AND {_NOT_PROFILE} LIMIT {_FLEET_READ}",
        params=_PROFILE_PARAMS,
    )
    return {
        (str(r["org"]), str(r["namespace"]), str(r["source_name"]), str(r["source_id"]))
        for r in rows
    }


async def document_notes(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The active `document` rules of the namespace that carry a note, every column
    `rule_row` writes: what a speaker erasure's retitle reads."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND kind = 'document' AND state = 'active' AND note != '' "
        f"ORDER BY source_name, rule_id LIMIT {_READ}",
        params={"org": org, "ns": namespace},
    )
    return [dict(r) for r in rows]


async def write_notes(
    org: str,
    namespace: str,
    rows: Sequence[tuple[Mapping[str, Any], str]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Each read row again with its new note, every other column as read, at one version
    past every source's newest row of the namespace: each touched source's
    `rules_version` moves. The caller holds the sources lease."""
    if not rows:
        return
    client = ch or _default_client()
    version = await next_version(client, TABLE, {"org": org, "namespace": namespace})
    written = [
        {**_stored(org, namespace, row), "note": note, "version": version} for row, note in rows
    ]
    await governance_journal.governed_write(TABLE, written, lambda: client.insert(TABLE, written))


def _stored(org: str, namespace: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """A read active row as written again."""
    created = row.get("created_at")
    return {
        "org": org,
        "namespace": namespace,
        "source_name": str(row["source_name"]),
        "rule_id": str(row["rule_id"]),
        "source_id": str(row.get("source_id") or NIL_SOURCE_ID),
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "kind": str(row["kind"]),
        "value": str(row["value"]),
        "match_keys": [str(k) for k in row.get("match_keys") or ()],
        "note": str(row.get("note") or ""),
        "state": "active",
        "created_by": str(row.get("created_by") or ""),
        "created_at": utc_instant(created) if isinstance(created, datetime) else utc_now(),
        "removed_by": "",
        "removed_at": None,
        "reason": str(row.get("reason") or ""),
        "requester": str(row.get("requester") or ""),
    }


async def next_rule_no(org: str, namespace: str, name: str, *, ch: _CHClient | None = None) -> int:
    """1 + the largest `n` of the source's `r_<n>` rows (set_rules also numbers past the
    ids its changes name, which a failed rule insert leaves without a row). The maximum
    over every version is the same, so no FINAL. It reads every row, profile rows
    included, so no number is reused."""
    row = await (ch or _default_client()).query_one(
        "SELECT max(toUInt32OrZero(substring(rule_id, 3))) AS n "
        f"FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        "AND source_name = {name:String}",
        params={"org": org, "ns": namespace, "name": name},
    )
    return int((row or {}).get("n") or 0) + 1


def rule_row(src: KnowledgeSource, rule: Rule, *, actor: str, version: int) -> dict[str, Any]:
    """An added rule's row, every column."""
    return {
        "org": src.org,
        "namespace": src.namespace,
        "source_name": src.name,
        "rule_id": rule.rule_id,
        "source_id": src.source_id or NIL_SOURCE_ID,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "kind": rule.kind,
        "value": json.dumps(dict(rule.value), sort_keys=True),
        "match_keys": list(rule.match_keys),
        "note": rule.note,
        "state": "active",
        "created_by": actor,
        "created_at": rule.created_at,
        "removed_by": "",
        "removed_at": None,
        "reason": rule.reason,
        "requester": rule.requester,
        "version": version,
    }


def removed_row(
    src: KnowledgeSource,
    rule_id: str,
    kind: str,
    *,
    created_by: str,
    created_at: datetime,
    actor: str,
    version: int,
) -> dict[str, Any]:
    """A removed rule's row: value, keys, note, reason and requester blanked, so no
    removed rule keeps a participant's identifier, a title or who asked."""
    return {
        "org": src.org,
        "namespace": src.namespace,
        "source_name": src.name,
        "rule_id": rule_id,
        "source_id": src.source_id or NIL_SOURCE_ID,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "kind": kind,
        "value": "{}",
        "match_keys": [],
        "note": "",
        "state": "removed",
        "created_by": created_by,
        "created_at": utc_instant(created_at),
        "removed_by": actor,
        "removed_at": utc_now(),
        "reason": "",
        "requester": "",
        "version": version,
    }


def removed_from_read(
    src: KnowledgeSource, row: Mapping[str, Any], *, actor: str, version: int
) -> dict[str, Any]:
    """A read row written removed and blanked from its readable columns: an unreadable
    rule, and a retired source's."""
    created = row.get("created_at")
    return removed_row(
        src,
        str(row.get("rule_id") or ""),
        str(row.get("kind") or ""),
        created_by=str(row.get("created_by") or ""),
        created_at=created if isinstance(created, datetime) else utc_now(),
        actor=actor,
        version=version,
    )


async def rules_next_version(
    org: str, namespace: str, name: str = "", *, ch: _CHClient | None = None
) -> int:
    """A version past the newest rule row of the source, or of every source of the
    namespace when `name` is '', profile rows included: a removed source's blanking takes
    its version here, so it is never older than a profile row it replaces."""
    key = {"org": org, "namespace": namespace, **({"source_name": name} if name else {})}
    return await next_version(ch or _default_client(), TABLE, key)


async def insert(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """The caller holds the sources lease and gave each row its version."""
    if rows:
        client = ch or _default_client()
        await governance_journal.governed_write(
            TABLE, rows, lambda: client.insert(TABLE, list(rows))
        )


async def delete_namespaces(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Every rule row of `namespaces`: the namespace erasure step's alone, which waits for
    the delete."""
    await (ch or _default_client()).execute(
        f"DELETE FROM {TABLE} "
        "WHERE org = {org:String} AND namespace IN {namespaces:Array(String)} "
        "SETTINGS lightweight_deletes_sync = 2",
        params={"org": org, "namespaces": sorted(set(namespaces))},
    )
