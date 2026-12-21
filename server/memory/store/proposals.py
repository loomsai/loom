"""The reads behind `memory.proposals`: a namespace's pending proposals.

A proposal is a `loom.memory` row with `status = 'proposed'`. The status is not in the
sort key, so under FINAL a statement that selects the value reads it for the rows it
scans, not for the page it keeps (181.5 MB for a page of 50 in a namespace of 60,000
rows of 8,000 bytes). The listing locates the rows under FINAL with no value, then reads
a preview by (memory_id, version) without FINAL for the rows it returns (13.4 MB for
the same page).

The locate statement does read the columns of a proposal's origin,
`cross_promoted_from_namespace`, `source_trace` and `source_class`: a `high` row has an
origin too, and the preview read names no `high` row. With a 49-byte trace on every row
of such a namespace the lineage and the trace add at most 0.7 MB to the 2.3 MB the
statement reads, and a 1,023-byte trace on every row adds up to 12.4 MB.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and, scope_where
from server.memory.domain.capture_review import (
    CAPTURE_SQL,
    NOT_DECIDED_REASONS,
    VISIBLE_PROPOSAL_SQL,
)


def _pending(
    org: str,
    namespace: str,
    *,
    prefix: str,
    tags: list[str],
    keys: list[str],
    scope: ReadFilters,
    captures_of: str | None = None,
    visible_to: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """The WHERE of the pending proposals inside `scope`, narrowed by prefix, tags and
    keys, with its parameters. `captures_of` keeps only captures (session memories
    waiting for review): '' every capture, an actor the captures that actor wrote; None
    (the default) every proposal. `visible_to` hides the captures another actor wrote,
    which wait for their own writer's review: None (the default) hides none."""
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "tombstoned_at IS NULL",
        "status = 'proposed'",
    ]
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if prefix:
        where.append("startsWith(memory_key, {p:String})")
        params["p"] = prefix
    if tags:
        where.append("hasAny(tags, {tags:Array(String)})")
        params["tags"] = list(tags)
    if keys:
        where.append("memory_key IN {keys:Array(String)}")
        params["keys"] = list(keys)
    if captures_of is not None:
        where.append(CAPTURE_SQL)
    if captures_of:
        where.append("actor = {me:String}")
        params["me"] = captures_of
    if visible_to is not None:
        where.append(VISIBLE_PROPOSAL_SQL)
        params["viewer"] = visible_to
    where.extend(scope_where(scope, params))
    return " AND ".join(where), params


async def count_pending(
    ch: _CHClient,
    org: str,
    namespace: str,
    *,
    prefix: str,
    tags: list[str],
    keys: list[str],
    scope: ReadFilters,
    captures_of: str | None = None,
    visible_to: str | None = None,
) -> int:
    """Every pending proposal that matches, past any cap, with no column read beyond the
    filter's. `captures_of` and `visible_to` as `_pending`."""
    where, params = _pending(
        org,
        namespace,
        prefix=prefix,
        tags=tags,
        keys=keys,
        scope=scope,
        captures_of=captures_of,
        visible_to=visible_to,
    )
    rows = await ch.query_all(
        f"""
        SELECT count() AS n
        FROM loom.memory FINAL
        WHERE {where}
        """,
        params=params,
    )
    return int((rows[0] if rows else {}).get("n") or 0)


async def count_captures(
    ch: _CHClient,
    org: str,
    namespace: str,
    *,
    prefix: str,
    tags: list[str],
    keys: list[str],
    scope: ReadFilters,
    captures_of: str,
    expiring_before: int,
) -> tuple[int, int]:
    """(waiting, expiring) over the captures a `mine` listing holds (`captures_of` as
    `_pending`): every one that matches, and those last written before the epoch second
    `expiring_before` (`capture_review.expiring_before`), which the expiry rule drops
    within 3 days. One statement; `status = 'proposed'` lets the status index prune."""
    where, params = _pending(
        org, namespace, prefix=prefix, tags=tags, keys=keys, scope=scope, captures_of=captures_of
    )
    params["expiring_before"] = int(expiring_before)
    rows = await ch.query_all(
        f"""
        SELECT count() AS waiting,
               countIf(updated_at < toDateTime({{expiring_before:UInt32}})) AS expiring
        FROM loom.memory FINAL
        WHERE {where}
        """,
        params=params,
    )
    row = rows[0] if rows else {}
    return int(row.get("waiting") or 0), int(row.get("expiring") or 0)


async def count_deleted_captures(
    ch: _CHClient,
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    captures_of: str,
    since: int,
) -> int:
    """The captures a `mine` listing covers (`captures_of` as `_pending`, any status)
    that were deleted at or after the epoch second `since`. A tombstone keeps any status,
    so no status index prunes: it reads the namespace's rows, or one actor's."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "since": int(since)}
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "tombstoned_at >= toDateTime({since:UInt32})",
        CAPTURE_SQL,
    ]
    if captures_of:
        where.append("actor = {me:String}")
        params["me"] = captures_of
    where.extend(scope_where(scope, params))
    rows = await ch.query_all(
        f"""
        SELECT count() AS n
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        """,
        params=params,
    )
    return int((rows[0] if rows else {}).get("n") or 0)


async def capture_queue(
    ch: _CHClient, org: str, namespace: str, actor: str, *, limit: int
) -> tuple[list[dict[str, Any]], int]:
    """The oldest-written `limit` captures `actor` keeps waiting in the namespace, oldest
    first, and how many it keeps waiting in all: each with its key, stored hash and `at`
    (`updated_at` in epoch seconds). The window count runs before the LIMIT, so the total
    counts every one. Under FINAL: the expiry rule decides on each row's newest version."""
    rows = await ch.query_all(
        f"""
        SELECT memory_key, content_sha256, toUnixTimestamp(updated_at) AS at,
               count() OVER () AS total
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND actor = {{actor:String}}
          AND status = 'proposed' AND tombstoned_at IS NULL AND {CAPTURE_SQL}
        ORDER BY updated_at, memory_id
        LIMIT {{n:UInt32}}
        """,
        params={"org": org, "ns": namespace, "actor": actor, "n": int(limit)},
    )
    return rows, int(rows[0]["total"]) if rows else 0


async def locate_pending(
    ch: _CHClient,
    org: str,
    namespace: str,
    *,
    prefix: str,
    tags: list[str],
    keys: list[str],
    scope: ReadFilters,
    cap: int,
    oldest_first: bool = False,
    after: tuple[datetime, str] | None = None,
    captures_of: str | None = None,
    visible_to: str | None = None,
) -> list[dict[str, Any]]:
    """The newest `cap` pending proposals that match, newest first, or with `oldest_first`
    the oldest `cap`, oldest first; with `after`, the `created_at` and the id of a located
    row, the `cap` that follow that row in the same order. `created_at` holds whole
    seconds, so the id orders those of one second, in the same direction: neither changes
    when a row is written again, so a row keeps its place between two reads. Each comes
    without its text: the key, the id (`mid`), the version, the stored hash, agent,
    `user_id`, `session_id`, actor, type, sensitivity, tags, `created`, `conflict_with`,
    the namespace in its lineage (`copied_from`), `source_trace`, `source_class`,
    `updated` (`updated_at` in epoch seconds, a capture's expiry clock), and the pin and
    attestation columns its stage reads (`memory_stage.row_stage`). `captures_of` and
    `visible_to` as `_pending`."""
    where, params = _pending(
        org,
        namespace,
        prefix=prefix,
        tags=tags,
        keys=keys,
        scope=scope,
        captures_of=captures_of,
        visible_to=visible_to,
    )
    params["cap"] = int(cap)
    direction, past = ("ASC", ">") if oldest_first else ("DESC", "<")
    if after is not None:
        where += f" AND (created_at, memory_id) {past} ({{at:DateTime}}, {{mid:UUID}})"
        params["at"], params["mid"] = after
    return await ch.query_all(
        f"""
        SELECT memory_key, toString(memory_id) AS mid, version, content_sha256, agent,
               user_id, session_id, actor, memory_type, sensitivity, tags,
               toString(created_at) AS created, conflict_with,
               cross_promoted_from_namespace AS copied_from, source_trace, source_class,
               toUnixTimestamp(updated_at) AS updated, pinned, verified_by, verified_sha256
        FROM loom.memory FINAL
        WHERE {where}
        ORDER BY created_at {direction}, memory_id {direction}
        LIMIT {{cap:UInt32}}
        """,
        params=params,
    )


# One row an identity whose key held other text than its current hash: the oldest
# write of the versions above the newest version of other text. An identity whose
# every version holds the current hash answers no row. One whose newest version holds
# other text (the row's version is not in the history yet, or the row was written again
# after it was located) answers the present time, so every run so far is set aside: a
# run that started after that version's write may have relied on its text. No value
# column and no FINAL: a version an unmerged part repeats moves no minimum and no maximum.
_TEXT_FLOORS_SQL = """
    WITH {idents:Array(Tuple(String, String, String, String, String))} AS idents
    SELECT memory_key,
           toUnixTimestamp(if(max(version) > any(last_other),
                              minIf(updated_at, version > last_other),
                              now())) AS floor
    FROM (
        SELECT agent, user_id, session_id, memory_key, version, updated_at,
               maxIf(version, NOT current) OVER (
                   PARTITION BY agent, user_id, session_id, memory_key
               ) AS last_other
        FROM (
            SELECT agent, user_id, session_id, memory_key, version, updated_at,
                   (agent, user_id, session_id, memory_key,
                    toStringCutToZero(content_sha256)) IN idents AS current
            FROM loom.memory_versions
            WHERE org = {org:String} AND namespace = {ns:String}
              AND (agent, user_id, session_id, memory_key)
                  IN arrayMap(i -> (i.1, i.2, i.3, i.4), idents)
        )
    )
    GROUP BY agent, user_id, session_id, memory_key
    HAVING any(last_other) > 0
"""


async def text_floors(
    ch: _CHClient, org: str, namespace: str, identities: list[tuple[str, str, str, str, str]]
) -> list[tuple[str, int]]:
    """For each `(agent, user_id, session_id, memory_key, content_sha256)` of
    `identities` whose key held other text before: the key and its floor, the second, in
    epoch seconds, its current text was first written in its present unbroken run of
    versions. Text that went A, B, A answers the second A; a version that keeps the hash
    (a pin, a tag) moves nothing. An identity whose key never held other text answers no
    pair. One whose history does not hold its hash above its newest other text answers
    the present time: no run so far is known to have relied on its text. The identities
    are bound a slice at a time, each in one slice, which answers its whole history;
    none, no statement."""
    rows = await query_all_sliced(
        ch, _TEXT_FLOORS_SQL, {"org": org, "ns": namespace, "idents": identities}, "idents"
    )
    return [(str(r["memory_key"]), int(r["floor"])) for r in rows]


class Preview(NamedTuple):
    """What the listing reads of a returned row: the first 400 bytes of its value, and
    its `grounding` and `evidence` columns, which hold a citing proposal's references."""

    text: str
    grounding: str
    evidence: str


async def fetch_previews(
    ch: _CHClient,
    org: str,
    namespace: str,
    pairs: list[tuple[str, int]],
    scope: ReadFilters,
) -> dict[tuple[str, int], Preview]:
    """The `Preview` of each located (memory_id, version) in `pairs`, read without
    FINAL. No pair, no statement. A `high` row answers nothing even when it is named:
    its value is readable by key only, so the caller leaves it out. Neither does a pair
    whose row was written again and merged since the locate, which keeps the newer
    version alone: the caller serves that row as not read."""
    if not pairs:
        return {}
    params: dict[str, Any] = {"org": org, "ns": namespace, "pairs": pairs}
    rows = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS mid, version, substring(value_preview, 1, 400) AS preview,
               grounding, evidence
        FROM loom.memory
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND (memory_id, version) IN {{pairs:Array(Tuple(UUID, UInt64))}}
          AND sensitivity != 'high'{scope_and(scope, params)}
        LIMIT 1 BY memory_id, version
        """,
        params=params,
    )
    return {
        (str(r["mid"]), int(r["version"])): Preview(
            str(r.get("preview") or ""), str(r.get("grounding") or ""), str(r.get("evidence") or "")
        )
        for r in rows
    }


async def same_text(
    ch: _CHClient,
    org: str,
    namespace: str,
    hashes: list[str],
    scope: ReadFilters,
    visible_to: str | None = None,
) -> dict[str, tuple[int, list[str]]]:
    """For each content hash of `hashes` that more than one key holds among the pending
    proposals inside `scope`: how many keys hold it, and the first six of them in key
    order. Equal text is an equal stored hash: no value is read. The prefix, tags and
    keys a listing was narrowed by do not narrow it, the captures `visible_to` hides
    (`_pending`) do. A `high` row is neither counted nor named, and two pending rows of
    one key are one key. The hashes are bound a slice at a time, each hash in one slice,
    which answers its whole group; none, no statement."""
    where, params = _pending(
        org, namespace, prefix="", tags=[], keys=[], scope=scope, visible_to=visible_to
    )
    params["hashes"] = list(hashes)
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT hash, count() AS n, groupArraySorted(6)(memory_key) AS first_keys
        FROM (
            SELECT content_sha256 AS hash, memory_key
            FROM loom.memory FINAL
            WHERE {where}
              AND sensitivity != 'high'
              AND content_sha256 IN {{hashes:Array(String)}}
            GROUP BY hash, memory_key
        )
        GROUP BY hash
        HAVING n > 1
        """,
        params,
        "hashes",
    )
    return {
        hash_text(r["hash"]): (int(r["n"]), [str(key) for key in r["first_keys"]]) for r in rows
    }


# The hashes of a batch whose newest row, under some identity of the namespace, is a
# proposal its writer saw rejected in review. Without FINAL: each identity's newest
# version decides (argMax by version), and the inner read keeps only the identities
# that hold such a rejected version, which the bloom index on content_sha256 and the
# status skip index narrow to a few granules. A decided version keeps its row's writer
# in `actor`, so the inner filter on it drops no identity the outer test would keep.
_REJECTED_BY_SQL = """
    SELECT DISTINCT head_sha
    FROM (
        SELECT argMax(content_sha256, version) AS head_sha,
               argMax(status, version) AS head_status,
               argMax(rejection_reason, version) AS head_reason,
               argMax(actor, version) AS head_actor,
               argMax(tombstoned_at IS NULL, version) AS head_live
        FROM loom.memory
        WHERE org = {org:String} AND namespace = {ns:String}
          AND (agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key
              FROM loom.memory
              WHERE org = {org:String} AND namespace = {ns:String}
                AND content_sha256 IN {shas:Array(String)}
                AND status = 'rejected' AND actor = {actor:String}
          )
        GROUP BY agent, user_id, session_id, memory_key
    )
    WHERE head_status = 'rejected' AND head_live AND head_actor = {actor:String}
      AND head_reason NOT IN {undecided:Array(String)}
      AND head_sha IN {shas:Array(String)}
    LIMIT {n:UInt32}
"""


async def rejected_by(
    ch: _CHClient, org: str, namespace: str, actor: str, shas: list[str]
) -> set[str]:
    """The hashes of `shas` whose newest row, under an identity of the namespace, is a
    proposal `actor` wrote and saw rejected for a reason other than the expiry rule's
    (`capture_review.NOT_DECIDED_REASONS`). A row rejected and then reopened, deleted or
    kept is not counted. The actor '' is the single user of a server without sign-in,
    who sends no token. No hash, no statement."""
    if not shas:
        return set()
    rows = await ch.query_all(
        _REJECTED_BY_SQL,
        params={
            "org": org,
            "ns": namespace,
            "actor": actor,
            "shas": list(shas),
            "undecided": list(NOT_DECIDED_REASONS),
            "n": len(shas),
        },
    )
    return {hash_text(r["head_sha"]) for r in rows}
