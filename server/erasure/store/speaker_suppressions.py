"""`loom.speaker_suppressions`: one person's hashed identifiers per namespace, which every
later discussion write of the namespace reads (docs/architecture/speaker-erasure.md).
Every statement of the table is here."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.core import governance_journal
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ

TABLE = "loom.speaker_suppressions"
_INSERT_SETTINGS = {"async_insert": 0, "wait_for_async_insert": 1}
# Every column a decoder reads: the suppressor's columns, then the release's.
_ACTIVE = (
    "entry_id, toString(erasure_id) AS erasure_id, reference, email_sha256, slack_id_sha256,"
    " name_sha256, title_token_sha256, retitled_sha256, selected, kept_titles, retitle_later,"
    " state, created_at, uid_sha256, added_sha256, form_sha256, unit_sha256, limited"
)
_EVERY = f"{_ACTIVE}, decision_reach, include_naming_decisions, counts"
# What a listed entry answers: never a hash of the person, only how many upstream ids.
_LISTED = (
    "entry_id, toString(erasure_id) AS erasure_id, reference, counts, retitle_later,"
    " created_at, length(uid_sha256) AS upstream_ids"
)


class Dropped(NamedTuple):
    """What one entry kept out of a namespace's writes."""

    turns: int
    comments: int  # change-history rows written without their text
    documents: int  # the documents it kept turns out of; a change is not one
    last: datetime | None


async def insert_entry(
    org: str,
    namespace: str,
    *,
    entry_id: str,
    erasure_id: str,
    reference: str,
    emails: Collection[str],
    slack_ids: Collection[str],
    names: Collection[str],
    title_tokens: Collection[str],
    retitled: Collection[str],
    kept_titles: Collection[str],
    selected: Mapping[str, Sequence[str]],
    decision_reach: Sequence[str],
    include_naming_decisions: bool,
    retitle_later: bool,
    counts: Mapping[str, int],
    uids: Collection[str] = (),
    added: Collection[str] = (),
    forms: Collection[str] = (),
    units: Collection[str] = (),
    limited: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """One `active` entry, its identity the namespace's (`-` for agent, user, session).
    `uids`, `added`, `forms` and `units` hold hashes, as their columns do."""
    row: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "entry_id": entry_id,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "erasure_id": uuid.UUID(erasure_id),
        "reference": reference,
        "email_sha256": sorted(emails),
        "slack_id_sha256": sorted(slack_ids),
        "name_sha256": sorted(names),
        "title_token_sha256": sorted(title_tokens),
        "retitled_sha256": sorted(retitled),
        "selected": {a: sorted(h) for a, h in selected.items()},
        "kept_titles": sorted(kept_titles),
        "decision_reach": list(decision_reach),
        "include_naming_decisions": int(include_naming_decisions),
        "retitle_later": int(retitle_later),
        "counts": json.dumps(dict(counts), sort_keys=True),
        "uid_sha256": sorted(uids),
        "added_sha256": sorted(added),
        "form_sha256": sorted(forms),
        "unit_sha256": sorted(units),
        "limited": int(limited),
        "state": "active",
        "version": time.time_ns(),
    }
    await _write(row, ch)


async def entry(
    org: str, namespace: str, entry_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """One entry in any state, every column: a resumed suppress must not revive a removed
    entry, and a removed entry still finishes its erasure on release."""
    with sequential_reads():
        return await (ch or _default_client()).query_one(
            f"SELECT {_EVERY} FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND entry_id = {id:String} LIMIT 1",
            {"org": org, "ns": namespace, "id": entry_id},
        )


async def active_entries(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's active entries in creation order, at most `limit`: the caller reads
    one past its bound and fails closed past it."""
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_ACTIVE} FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " ORDER BY created_at, entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "cap": limit},
        )


async def entries_erased_whole_at(
    org: str, namespace: str, address_sha256: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's active entries that erased the document at `address_sha256` whole
    (`added_sha256`), in creation order, at most `limit`: what one write's content test
    reads when it applies no suppressor. The inner read finds their ids from the narrow
    columns alone, and the outer reads every column of those ids by the sort key, so a
    namespace's other entries cost no hash column but `added_sha256`."""
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_ACTIVE} FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active' AND entry_id IN ("
            f" SELECT entry_id FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " AND has(added_sha256, {at:String}))"
            " ORDER BY created_at, entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "at": address_sha256, "cap": limit},
        )


async def active_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'",
            {"org": org, "ns": namespace},
        )
    return int((row or {}).get("n") or 0)


async def entry_ids(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """The ids of the namespace's active entries, at most `limit`."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT entry_id FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " ORDER BY entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "cap": limit},
        )
    return [str(r["entry_id"]) for r in rows]


async def page(
    org: str,
    namespace: str,
    *,
    limit: int,
    after: tuple[datetime, str] | None,
    email_hash: str = "",
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's active entries newest first, from just past `after` (the
    `created_at` and entry id of the last one read); with `email_hash`, only the entry
    whose emails hold that hash."""
    where = "org = {org:String} AND namespace = {ns:String} AND state = 'active'"
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    if email_hash:
        where += " AND has(email_sha256, {h:String})"
        params["h"] = email_hash
    if after is not None:
        where += " AND (created_at, entry_id) < ({at:DateTime64(3)}, {id:String})"
        params |= {"at": after[0], "id": after[1]}
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_LISTED} FROM {TABLE} FINAL WHERE {where}"
            " ORDER BY created_at DESC, entry_id DESC LIMIT {lim:UInt32}",
            params,
        )


def _next_version(
    org: str, namespace: str, row: Mapping[str, Any], **changes: Any
) -> dict[str, Any]:
    """The next version of `row` (every column `entry` read, carried as read), its
    identity the namespace's, with `changes` applied: a column a later release reads is
    carried with no change here."""
    return {
        **row,
        "org": org,
        "namespace": namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "erasure_id": uuid.UUID(str(row["erasure_id"])),
        **changes,
        "version": time.time_ns(),
    }


async def mark_removed(
    org: str, namespace: str, row: Mapping[str, Any], *, by: str, ch: _CHClient | None = None
) -> None:
    """The next version of `row` (as `entry` read it): `removed` by `by`, now. Every other
    column is the row's, so the erasure's release still reads what it recorded."""
    removed = _next_version(
        org, namespace, row, state="removed", removed_by=by, removed_at=naive_utc_now_ms()
    )
    await _write(removed, ch)


async def _write(row: dict[str, Any], ch: _CHClient | None) -> None:
    client = ch or _default_client()
    await governance_journal.governed_write(
        TABLE, [row], lambda: client.insert(TABLE, [row], settings=_INSERT_SETTINGS)
    )


async def dropped_counts(
    org: str, namespace: str, entry_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Dropped]:
    """Per entry id, the turns it kept out and of how many documents, the change-history
    rows it wrote without their text, and when it last kept anything out, from the
    namespace's `speaker.suppressed` audit rows: each document, and each kind of row of a
    change (its own text, its review comments), counted once at its largest drop (a
    thread written again writes a row each time; a change's own text is written by its
    history row and its item row). A drop in a mirrored source's copy is filed under the
    mirror, so no namespace counts it."""
    if not entry_ids:
        return {}
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT e, sum(t) AS turns, sum(c) AS comments, countIf(t > 0) AS documents,"
            " max(last) AS last FROM ("
            " SELECT JSONExtractString(subject, 'entry_id') AS e,"
            " JSONExtractString(subject, 'address_sha256') AS a,"
            " JSONExtractString(subject, 'kind') AS k,"
            " max(JSONExtractUInt(subject, 'turns')) AS t,"
            " max(JSONExtractUInt(subject, 'comments')) AS c, max(ts) AS last"
            " FROM loom.audit_log"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND event_type = 'speaker.suppressed'"
            " AND JSONExtractString(subject, 'entry_id') IN {ids:Array(String)}"
            " GROUP BY e, a, k"
            ") GROUP BY e",
            {"org": org, "ns": namespace, "ids": list(entry_ids)},
        )
    return {
        str(r["e"]): Dropped(int(r["turns"]), int(r["comments"]), int(r["documents"]), r["last"])
        for r in rows
    }


async def delete_entries_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """A namespace erasure's step: every entry of the namespace, any state."""
    return await delete_scoped(TABLE, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


__all__ = [
    "TABLE",
    "Dropped",
    "active_count",
    "active_entries",
    "delete_entries_by_namespace",
    "dropped_counts",
    "entries_erased_whole_at",
    "entry",
    "entry_ids",
    "insert_entry",
    "mark_removed",
    "page",
]
