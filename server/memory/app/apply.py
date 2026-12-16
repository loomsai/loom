"""memory.apply — a wide write names its scope, its limit and its reason,
and previews by default.

The rule is about the target, not the verb: every wide write addresses
`ids | filter | search | all`, a filter or search target must carry a numeric
`limit`, and `all` is refused without a dry run or an explicit confirmation.
`memory.clear` demands a confirm subject, `memory.consolidate` a limit and a dry
run, `memory.delete` takes one key; none of them covers "forget everything
tagged q3-migration" or "lock every runbook I wrote last week".

`memory.apply` is that one grammar over loom's existing write paths:

    target   keys | filter | search | rows   (exactly one; `all` is memory.clear)
    limit    required for filter and search; keys and rows are their own limit
    action   delete | expire | lock | label | demote
    dry_run  True by default — the enforcing call says dry_run=false and names
             `rows`, the rows a preview answered, each with its version
    reason   required; carried where a column exists (lock_reason,
             expire_reason) and into the trace for every row

Resolution is one primary-key-pinned read (org, namespace, agent[, user,
session]) with the filters and `LIMIT n + 1` so truncation is reported,
or one search call, over-fetched per key, read up to one past `limit` of
the caller's rows, or for `rows` one bulk read of the named keys under the
call's exact identity, or one per part when the keys exceed one statement
parameter. Execution goes through the same handlers a single-row call uses —
the delete (on ClickHouse the versioned delete), touch, lock — so every guard
(locks, policy, blacklist) fires per row; a 423 becomes a `refused` row,
never a failed batch. Label and demote are the two writes loom had no
single-row op for; they are version rows here, mirrored onto the
embeddings table the way touch mirrors expiry. Never an ALTER UPDATE on
loom.memory.

Each write lands only over the head `resolve` returned (`resolved_head`): a row
written since is `refused`, not written over and not `failed`, which a client
retries. A row named in `rows` is acted on only while that head carries the
version the caller names (`apply_named`), so the write changes the rows a
preview showed, at the versions it showed, and nothing is kept between the
two calls.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from server.core import pg
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now, to_naive_utc_second
from server.core.datetimes import to_naive_utc as _naive
from server.core.errors import LoomServerError, caller_text
from server.core.hashing import served_content_sha256
from server.core.logging_config import request_id_var
from server.core.numbers import float32
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_apply import (
    ApplyDemote,
    ApplyExpire,
    ApplyFilter,
    ApplyLabel,
    ApplyLock,
    ApplyRow,
    ApplyRowRef,
    ApplyTarget,
)
from server.memory.api.models_crud import (
    MemoryDeleteInput,
    MemoryDeleteOutput,
    MemoryDeleteVersionInput,
    MemoryDeleteVersionOutput,
    MemoryTouchInput,
)
from server.memory.api.models_lock import MemoryLockInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.domain import lock as _lock
from server.memory.domain import trust
from server.memory.domain.delete_marks import TRACE_BODY_SQL, trace_body
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.request_repo import without_request_repo
from server.memory.domain.resolved_head import (
    NO_LIVE_HEAD_DETAIL,
    ROW_CHANGED_DETAIL,
    ROW_CHANGED_SINCE_PREVIEW_DETAIL,
)
from server.memory.domain.search_types import hit_row_key, names_row
from server.memory.store.pg_memory import AdmissionContendedError

log = logging.getLogger(__name__)
# The statuses a single-row handler refuses with, rather than fails.
_REFUSED_STATUS = frozenset({403, 409, 422, 423})


# Which lock class each action is (label is metadata: no lock gates it).
_LOCK_CLASS: dict[str, str | None] = {
    "delete": "delete",
    "expire": "expire",
    "lock": None,
    "label": None,
    "demote": "value",
}


def _ttl_from(ttl_seconds: int | None, until: datetime | None) -> int:
    if ttl_seconds is not None:
        return int(ttl_seconds)
    assert until is not None
    secs = int((_naive(until) - naive_utc_now()).total_seconds())
    if secs < 1:
        raise HTTPException(
            status_code=422,
            detail={"code": "VALIDATION", "message": "`until` must be in the future"},
        )
    return secs


# ---------------------------------------------------------------- resolve


def _in_window(f: ApplyFilter, created_at: datetime | None) -> bool:
    if f.created_before is None and f.created_after is None:
        return True
    if created_at is None:
        return False
    created = to_naive_utc_second(created_at)
    return (f.created_before is None or created < to_naive_utc_second(f.created_before)) and (
        f.created_after is None or created >= to_naive_utc_second(f.created_after)
    )


def _marks(row: Any) -> dict[str, bool]:
    """The three marks a wide write shows of a row before it writes: the row is pinned,
    its attestation binds its current content (the stored hash, as
    `copy_rules.verified_by_another` reads it), and it carries file rules."""
    return {
        "pinned": bool(row.pinned),
        "verified": trust.attests(row.verified_by, row.verified_sha256, row.content_sha256),
        "has_files": bool(row.files),
    }


def _mark_clauses(f: ApplyFilter) -> list[str]:
    """The ClickHouse form of the filter's narrowing predicates, one constant clause for
    each one given: the rows `_marks` marks, or with `false` the rows it does not."""
    from server.memory.store.sql import attested_sql

    clauses = []
    if f.pinned is not None:
        clauses.append("pinned = 1" if f.pinned else "pinned = 0")
    if f.verified is not None:
        clauses.append(attested_sql() if f.verified else "NOT " + attested_sql())
    if f.has_files is not None:
        clauses.append("notEmpty(files)" if f.has_files else "empty(files)")
    return clauses


def _matches(f: ApplyFilter, row: Any) -> bool:
    """Whether a row matches the filter, as the ClickHouse read selects it: times to the
    second (a DateTime) and `confidence` as a Float32."""
    tags = set(row.tags or [])
    marks = _marks(row)
    return (
        row.tombstoned_at is None
        and (not f.memory_type or row.memory_type == f.memory_type)
        and (not f.tags_any or bool(tags & set(f.tags_any)))
        and set(f.tags_all) <= tags
        and (not f.key_prefix or row.memory_key.startswith(f.key_prefix))
        and _in_window(f, row.created_at)
        and (
            f.confidence_lte is None or float32(row.confidence or 0.0) <= float32(f.confidence_lte)
        )
        and (not f.source_trace or trace_body(row.source_trace) == f.source_trace)
        and (f.pinned is None or marks["pinned"] is f.pinned)
        and (f.verified is None or marks["verified"] is f.verified)
        and (f.has_files is None or marks["has_files"] is f.has_files)
    )


async def resolve(input: Any) -> tuple[list[Any], bool]:
    """Return (rows, truncated). One PK-pinned read for keys/filter; one
    search call for search; for rows one bulk read under the call's exact identity,
    or one per part when the keys exceed one statement parameter.
    Rows are hydrated MemoryRow objects."""
    import server.memory.store as memory_repo

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    target: ApplyTarget = input.target
    if target.keys:
        rows = []
        for key in dict.fromkeys(target.keys):  # de-dup, keep order
            row = await memory_repo.get_by_key(
                identity, key, fresh=True, strong=True, scope=WHOLE_NAMESPACE
            )
            if row is not None:
                rows.append(row)
        return rows, False
    if target.rows:
        # Only by key under the call's identity, never by `memory_id`: a row no preview
        # of this identity could show cannot be named.
        rows = []
        # One read when the keys fit one statement parameter, as 1,000 keys of 60 bytes
        # do; ClickHouse refuses a longer parameter, so longer keys are read in parts.
        for part in chunks([ref.memory_key for ref in target.rows]):
            rows += await memory_repo.get_many_by_keys(
                identity, part, strong=True, scope=WHOLE_NAMESPACE
            )
        return rows, False
    limit = int(input.limit)
    if target.filter:
        f = target.filter
        where = [
            "org = {org:String}",
            "namespace = {ns:String}",
            "agent = {agent:String}",
            "user_id = {uid:String}",
            "session_id = {sid:String}",
            "tombstoned_at IS NULL",
        ]
        params: dict[str, Any] = {
            "org": input.org,
            "ns": input.namespace,
            "agent": input.agent,
            "uid": input.user_id,
            "sid": input.session_id,
            "lim": limit + 1,
        }
        if f.memory_type:
            where.append("memory_type = {mt:String}")
            params["mt"] = f.memory_type
        if f.tags_any:
            where.append("hasAny(tags, {tags_any:Array(String)})")
            params["tags_any"] = list(f.tags_any)
        if f.tags_all:
            where.append("hasAll(tags, {tags_all:Array(String)})")
            params["tags_all"] = list(f.tags_all)
        if f.key_prefix:
            where.append("startsWith(memory_key, {kp:String})")
            params["kp"] = f.key_prefix
        if f.created_before is not None:
            where.append("created_at < {cb:DateTime}")
            params["cb"] = _naive(f.created_before)
        if f.created_after is not None:
            where.append("created_at >= {ca:DateTime}")
            params["ca"] = _naive(f.created_after)
        if f.confidence_lte is not None:
            where.append("confidence <= {cl:Float32}")
            params["cl"] = float(f.confidence_lte)
        if f.source_trace:
            where.append(f"{TRACE_BODY_SQL} = {{st:String}}")
            params["st"] = f.source_trace
        where += _mark_clauses(f)
        from server.core.ch import get_client

        ch = get_client()
        raw = await ch.query_all(
            memory_repo._MEMORY_FINAL_PROJECTION
            + "\n        WHERE "
            + "\n          AND ".join(where)
            + "\n        ORDER BY created_at DESC\n        LIMIT {lim:UInt32}",
            params=params,
        )
        # ClickHouse's copies, swapped for the authority's heads: a newer head is applied
        # to while it still matches the filter, so a key whose delivery is parked is not
        # passed over on every call.
        truncated = len(raw) > limit
        rows = await memory_repo.current_heads(
            [memory_repo._hydrate(r) for r in raw], lambda _, h: _matches(f, h)
        )
        return rows[:limit], truncated
    # search
    from server.memory.app.search import handle_memory_search
    from server.memory.app.search.scoring import per_key_fetch

    assert target.search is not None
    # No `session_id`: a session filter would leave out a long value's set chunks. One row
    # past `limit` says `truncated`.
    top_k = per_key_fetch(limit + 1)
    # Every match, those an instruction file of the request's repository carries
    # included: a wide write reaches each row it matched.
    with without_request_repo():
        out = await handle_memory_search(
            MemorySearchInput(
                org=input.org,
                namespace=input.namespace,
                agent=input.agent,
                user_id=input.user_id,
                query=target.search.query,
                top_k=top_k,
                namespace_scope="this",
            )
        )
    rows = []
    seen: set[str] = set()
    mine = (input.agent, input.user_id, input.session_id)

    def is_mine(hit: Any) -> bool:
        # the caller's own row; a hit that names none (a record) reads its key under the
        # caller's identity
        owner = hit_row_key(hit, input.namespace)
        return not names_row(hit) or (owner.agent, owner.user_id, owner.session_id) == mine

    for hit in out.results:
        if target.search.min_score is not None and hit.similarity < target.search.min_score:
            continue
        key = hit.memory_key
        if key in seen or not is_mine(hit):
            continue
        seen.add(key)
        row = await memory_repo.get_by_key(
            identity, key, fresh=True, strong=True, scope=WHOLE_NAMESPACE
        )
        if row is not None:
            rows.append(row)
            if len(rows) > limit:  # one row past `limit`: more matched
                return rows[:limit], True
    # the search does not filter by writer: a window it filled may have cut off more of
    # the caller's rows, whoever holds its last hits
    window = out.top_k_ceiling or top_k
    return rows, len(out.results) >= window


# ---------------------------------------------------------------- execute


def _clamp(v: float, floor: float) -> float:
    return round(max(floor, min(1.0, v)), 4)


def _demoted(row: Any, spec: ApplyDemote) -> tuple[float, float]:
    """The confidence of `row` as read and the confidence the demotion leaves it. The
    preview, the write and the answer share this one computation."""
    conf = float(getattr(row, "confidence", 1.0) or 0.0)
    if spec.confidence_delta is not None:
        return conf, _clamp(conf + spec.confidence_delta, spec.floor)
    return conf, _clamp(conf * float(spec.confidence_factor or 1.0), spec.floor)


async def _label(row: Any, spec: ApplyLabel, *, reason: str) -> int:
    import server.memory.store as memory_repo
    from server.core.ch import get_client

    current = list(getattr(row, "tags", None) or [])
    if spec.mode == "replace":
        new = list(dict.fromkeys(spec.tags))
    elif spec.mode == "remove":
        drop = set(spec.tags)
        new = [t for t in current if t not in drop]
    else:
        new = list(dict.fromkeys(current + [t for t in spec.tags if t not in current]))
    if new == current:
        return 0
    version = memory_repo.version_over(row)
    vrow = memory_repo.build_memory_version_row(
        row, version=version, tags=new, updated_at=memory_repo.written_now()
    )
    await memory_repo.insert_versions_over_heads([vrow], [row], ch=get_client(), exact=True)
    await _mirror(row, version=version, tags=new)
    return version


async def _demote(row: Any, spec: ApplyDemote, *, reason: str) -> int:
    import server.memory.store as memory_repo
    from server.core.ch import get_client

    conf, new_conf = _demoted(row, spec)
    if abs(new_conf - conf) < 1e-6:
        return 0
    version = memory_repo.version_over(row)
    vrow = memory_repo.build_memory_version_row(
        row, version=version, confidence=new_conf, updated_at=memory_repo.written_now()
    )
    await memory_repo.insert_versions_over_heads([vrow], [row], ch=get_client(), exact=True)
    await _mirror(row, version=version, confidence=new_conf)
    return version


async def _mirror(row: Any, *, version: int, **overrides: Any) -> None:
    """Keep the embeddings rows (what search reads) in step: a re-emit of the key's
    live rows of the content the call read, at `version` (that of the memory row it
    wrote), with the changed columns; a search row of other content, or at or above
    `version` (a later write's), keeps its own.
    Never a lightweight UPDATE — its patch part would switch the fact leg's
    codes-first read off for every search. Non-fatal: the
    loom.memory version row already landed; a stray embedding is the known,
    tolerated failure mode."""
    import server.memory.store as memory_repo

    if row.sensitivity == "high":  # a 'high' head keeps no vector
        return
    key = memory_repo.identity_key(row)
    try:
        # A row written before hashes holds a placeholder every version shares.
        sha = row.content_sha256
        if not is_content_hash(sha):
            sha = served_content_sha256(row.value)
        await memory_repo.reemit_embedding_rows_for_keys(
            [(key, {**overrides, "version": version})], of_content={key: sha}
        )
    except Exception as e:  # noqa: BLE001 — the loom.memory row already landed
        log.warning("memory.apply: embeddings mirror failed for %s: %s", row.memory_key, e)


def _selected(row: Any) -> dict[str, Any]:
    """What every answer row says of the head the call read, before any write: its
    identity, its version and its marks."""
    return {
        "memory_key": row.memory_key,
        "memory_id": str(row.memory_id),
        "agent": row.agent,
        "user_id": row.user_id,
        "session_id": row.session_id,
        "version": row.version,
        **_marks(row),
    }


async def apply_named(head: Any | None, ref: ApplyRowRef, input: Any) -> ApplyRow:
    """Apply `input.action` to one row of `target.rows`: only while `head`, the key's
    live head under the call's identity, carries the version the caller named. A key
    with no such head answers the same whether it was never written, is erased or is
    held by another identity."""
    if head is None:
        return ApplyRow(
            memory_key=ref.memory_key,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            status="refused",
            detail=NO_LIVE_HEAD_DETAIL,
        )
    if head.version != ref.version:
        return ApplyRow(
            **_selected(head), status="refused", detail=ROW_CHANGED_SINCE_PREVIEW_DETAIL
        )
    return await apply_one(head, input)


async def _delete(row: Any, ident: dict[str, str], base: dict[str, Any]) -> ApplyRow:
    """Tombstone `row` only while it is its key's live head. Under Postgres the delete's
    commit checks the head in its own transaction, so it takes no key lease and runs no
    check after the tombstone; on ClickHouse the versioned delete does both."""
    from server.memory.app.handlers import handle_memory_delete, handle_memory_delete_version

    out: MemoryDeleteOutput | MemoryDeleteVersionOutput
    if pg.enabled():
        out = await handle_memory_delete(
            MemoryDeleteInput(**ident, memory_key=row.memory_key), expected_version=row.version
        )
    else:
        out = await handle_memory_delete_version(
            MemoryDeleteVersionInput(**ident, memory_key=row.memory_key, version=row.version)
        )
        if out.reason == "version_changed":
            return ApplyRow(**base, status="refused", detail=ROW_CHANGED_DETAIL)
    if out.tombstoned:
        return ApplyRow(**{**base, "version": out.version}, status="applied")
    # `found: false`: the key holds no live row, which is what a delete asks for.
    return ApplyRow(**base, status="noop")


async def apply_one(row: Any, input: Any) -> ApplyRow:
    """Apply `input.action` to one resolved row through the single-row
    handlers, each held to `row.version`, translating a refusal into a row status."""
    from server.memory.app.handlers import handle_memory_touch
    from server.memory.app.lock import handle_memory_lock

    base = _selected(row)
    ident = {
        "org": row.org,
        "namespace": row.namespace,
        "agent": row.agent,
        "user_id": row.user_id,
        "session_id": row.session_id,
    }
    lock_class = _LOCK_CLASS[input.action]
    mode = _lock.effective_mode(row)
    if lock_class and mode and lock_class in _lock.REFUSES[mode]:
        return ApplyRow(
            **base,
            status="refused",
            detail=f"locked {mode}: {row.lock_reason or 'no reason recorded'}",
        )
    # A demote row that would be written, is written or needs no change states the
    # confidence before and after; every other row states neither.
    stated: dict[str, Any] = {}
    if input.action == "demote":
        before, after = _demoted(row, input.demote)
        stated = {"confidence": round(before, 4), "confidence_after": after}
    if input.dry_run:
        return ApplyRow(**base, **stated, status="would_apply")
    try:
        if input.action == "delete":
            return await _delete(row, ident, base)
        if input.action == "expire":
            spec: ApplyExpire = input.expire
            out_t = await handle_memory_touch(
                MemoryTouchInput(
                    **ident,
                    memory_key=row.memory_key,
                    ttl_seconds=_ttl_from(spec.ttl_seconds, spec.until),
                    on_expire=spec.on_expire,
                    expire_reason=input.reason,
                ),
                expected_version=row.version,
            )
            return ApplyRow(**{**base, "version": out_t.version}, status="applied")
        if input.action == "lock":
            spec_l: ApplyLock = input.lock
            out_l = await handle_memory_lock(
                MemoryLockInput(
                    **ident,
                    memory_key=row.memory_key,
                    mode=spec_l.mode,
                    reason=input.reason,
                    until=spec_l.until,
                    ttl_seconds=spec_l.ttl_seconds,
                ),
                expected_version=row.version,
            )
            return ApplyRow(**{**base, "version": out_l.version}, status="applied")
        if input.action == "label":
            v = await _label(row, input.label, reason=input.reason)
        else:
            v = await _demote(row, input.demote, reason=input.reason)
        if v:
            return ApplyRow(**{**base, "version": v}, **stated, status="applied")
        return ApplyRow(**base, **stated, status="noop")
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
        code = str(detail.get("code", e.status_code))
        if e.status_code in _REFUSED_STATUS:
            return ApplyRow(
                **base, status="refused", detail=f"{code}: {detail.get('message', '')}"[:300]
            )
        return ApplyRow(
            **base, status="failed", detail=f"{code}: {detail.get('message', '')}"[:300]
        )
    except AdmissionContendedError:
        # An exact write found another head under the key's fence. A 503 would invite a
        # retry of the same row; the caller resolves again instead.
        return ApplyRow(**base, status="refused", detail=ROW_CHANGED_DETAIL)
    except LoomServerError as e:  # a typed error's message is written for the caller
        if e.status_code in _REFUSED_STATUS:
            return ApplyRow(**base, status="refused", detail=caller_text(e)[:300])
        log.warning("memory.apply: %s failed for %s: %s", input.action, row.memory_key, e)
        return ApplyRow(**base, status="failed", detail=caller_text(e)[:300])
    except Exception as e:  # one row's failure must not fail the batch
        log.exception("memory.apply: %s failed for %s", input.action, row.memory_key)
        # The exception's text can carry a statement or another row's values: the
        # caller gets its kind and the request id, the server log the rest.
        rid = request_id_var.get() or "-"
        return ApplyRow(
            **base,
            status="failed",
            detail=f"{type(e).__name__}: see the server log, request_id={rid}",
        )
