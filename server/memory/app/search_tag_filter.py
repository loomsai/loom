"""The hard tag filter's belt, and the stored row a hit is judged on.

Every fact-table leg of memory.search carries a request's hard `tags` in its
SQL. The belt runs after fusion so a leg added later without that clause is
caught and disclosed (`retrieval_work.tag_filter_dropped`) instead of served;
memory.ask applies the same belt to its own pool.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core.ch import get_client
from server.core.datetimes import parse_iso_dt
from server.memory.api.models_crud import _MemoryListEntry
from server.memory.domain.search_sql import hard_tag_filter
from server.memory.domain.search_types import is_shared_row
from server.observability import degradations

log = logging.getLogger(__name__)


def request_hard_tags(input: Any) -> list[str]:
    """The request's hard tag filter, [] under `tags_soft`."""
    return hard_tag_filter(getattr(input, "tags", None), getattr(input, "tags_soft", False))


# The hit sources that are rows of loom.memory_embeddings — the only rows that
# carry `tags`, so the only ones a hard tag filter can be checked against.
# Chunks, digests, entity summaries, observations, derived / computed evidence
# and record projections live in other tables and are outside the predicate.
_TAGGED_ROW_SOURCES = frozenset({"fact", "anchor"})


def stamp_row_tags[HitT](hit: HitT, tags: Any) -> HitT:
    """Remember the stored row's tags on the wire hit, privately,
    as the leg read them; the belt checks the hard filter against this."""
    try:
        hit._row_tags = tuple(str(t) for t in (tags or []) if t)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 — a foreign hit type stays as it is
        pass
    return hit


def tagged_row_hit(hit: Any) -> bool:
    source = str(getattr(hit, "source", "fact") or "fact")
    key = str(getattr(hit, "memory_key", "") or "")
    return source in _TAGGED_ROW_SOURCES and bool(key) and not key.startswith("chunk:")


def stored_row(hit: Any) -> tuple[Sequence[str] | None, str, datetime | None] | None:
    """(tags, session id, written at) of the memory row a hit serves, tags None when no
    read gave them and the time None when it is not known; None for a hit that serves no
    memory row a scope can hold: a chunk, a digest or another derived hit, and a shared
    copy (`loom.shared` holds no tags). A memory.for_file row (a dict) and a memory.list
    entry carry their own. A search hit is judged on the tags its scope label came from
    (`_scope_tags`: the head read's, fresher than a leg's), else on the ones a leg or the
    `include_tags` point read stamped (`_row_tags`). A search hit's wire `tags` are never
    read: a failed point read leaves them [], and a leg's copy can lag the head."""
    if isinstance(hit, Mapping):
        return (
            hit.get("tags"),
            str(hit.get("session_id") or ""),
            parse_iso_dt(hit.get("created_at")),
        )
    if isinstance(hit, _MemoryListEntry):
        return hit.tags, hit.session_id, parse_iso_dt(hit.created_at)
    if not tagged_row_hit(hit) or is_shared_row(hit) or getattr(hit, "governed", None):
        return None
    tags = getattr(hit, "_scope_tags", None)
    identity = getattr(hit, "_row_identity", None)
    return (
        tags if tags is not None else getattr(hit, "_row_tags", None),
        identity[2] if identity else str(getattr(hit, "session_id", "") or ""),
        parse_iso_dt(getattr(hit, "created_at", None)),
    )


# The live rows' tags under each (namespace, memory_key), by the writer's identity
# (agent, user_id, session_id): one key is often live under several writers.
RowTags = dict[tuple[str, str], dict[tuple[str, str, str], tuple[str, ...]]]


async def read_row_tags(org: str, namespaces: list[str], keys: list[str]) -> RowTags:
    """One keyed statement: the tags of each live row of `keys` across `namespaces`."""
    rows = await get_client().query_all(
        """
        SELECT namespace, agent, user_id, session_id, memory_key, any(tags) AS tags
        FROM loom.memory_embeddings FINAL
        WHERE org = {org:String} AND namespace IN {nss:Array(String)}
          AND memory_key IN {keys:Array(String)} AND tombstoned_at IS NULL
        GROUP BY namespace, agent, user_id, session_id, memory_key
        """,
        {"org": org, "nss": sorted(set(namespaces)), "keys": sorted(set(keys))},
    )
    found: RowTags = {}
    for r in rows:
        writers = found.setdefault((str(r["namespace"]), str(r["memory_key"])), {})
        writer = (str(r["agent"]), str(r["user_id"]), str(r["session_id"]))
        writers[writer] = tuple(str(t) for t in (r.get("tags") or []) if t)
    return found


def tags_of_hit(hit: Any, found: RowTags, namespace: str) -> tuple[str, ...] | None:
    """The tags of the row `hit` serves, from a `read_row_tags` answer: its writer's row
    when the hit names its writer (`_row_identity`), else the tags every live row of its
    key holds. None when the read found no such row, or the key's rows hold different
    tags: another writer's tags would decide the row's scope."""
    writers = found.get((str(getattr(hit, "namespace", "") or namespace), str(hit.memory_key)))
    if not writers:
        return None
    identity = getattr(hit, "_row_identity", None)
    if identity is not None:
        return writers.get(tuple(identity))
    held = {frozenset(tags) for tags in writers.values()}
    return next(iter(writers.values())) if len(held) == 1 else None


async def enforce_hard_tag_filter(
    hits: list[Any], input: Any, work: dict[str, Any], namespaces: list[str] | None = None
) -> list[Any]:
    """The belt: after every leg has fused, no memory row that
    lacks each of the request's hard `tags` survives into the served window.
    Every fact-table leg carries the predicate in SQL, so this drops
    nothing on a healthy path; it is here so a leg added later without the
    clause is caught and disclosed (`retrieval_work.tag_filter_dropped`)
    rather than served. Rows whose leg stamped `_row_tags` are checked in
    process; the rest are point-read in one statement, and a row it cannot
    tell from another writer's (`tags_of_hit`) is dropped. Fail-open on that
    read (`tag_filter_unverified` counts the rows it could not check).
    A request with no hard filter returns the list untouched and adds no key."""
    hard_tags = request_hard_tags(input)
    if not hard_tags or not hits:
        return hits
    wanted = set(hard_tags)
    unknown = [h for h in hits if tagged_row_hit(h) and getattr(h, "_row_tags", None) is None]
    by_key: RowTags = {}
    unverified = 0
    if unknown:
        nss = sorted(
            {str(getattr(h, "namespace", "") or input.namespace) for h in unknown}
            | set(namespaces or [])
        )
        try:
            by_key = await read_row_tags(input.org, nss, [str(h.memory_key) for h in unknown])
        except Exception as e:  # noqa: BLE001 — a belt never fails a search
            degradations.partial("memory.search", "tag_belt_unverified", e)
            log.warning(
                "memory.search: hard tag belt read failed (kept %d rows): %s", len(unknown), e
            )
            unverified = len(unknown)
            by_key = {}
    kept: list[Any] = []
    dropped = 0
    for h in hits:
        if not tagged_row_hit(h):
            kept.append(h)
            continue
        row_tags = getattr(h, "_row_tags", None)
        if row_tags is None:
            if unverified:
                kept.append(h)
                continue
            # stamped only when known: the scope check reads the stamp too
            row_tags = tags_of_hit(h, by_key, input.namespace)
            if row_tags is not None:
                stamp_row_tags(h, row_tags)
        if row_tags is not None and wanted.intersection(row_tags):
            kept.append(h)
        else:
            dropped += 1
    work["tag_filter_dropped"] = int(work.get("tag_filter_dropped", 0)) + dropped
    if unverified:
        work["tag_filter_unverified"] = int(work.get("tag_filter_unverified", 0)) + unverified
    if dropped:
        log.warning(
            "memory.search: %d fused row(s) lacked the hard tag filter %s and were dropped "
            "(a leg served past its predicate)",
            dropped,
            hard_tags,
        )
    return kept
