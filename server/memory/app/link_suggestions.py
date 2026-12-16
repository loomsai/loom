"""Reads of the link and kind suggestions the suggestion pass made, in the caller's read
scope: the review list and its count (`memory.suggestions`), and the pending suggestions
naming some keys (the chain read).

A suggestion names its ends by row id, at the revisions it was made from
(`memory_sha256`, `target_sha256`). It is shown only while the caller can read both ends
at those revisions, each served, or held for review where the caller sees the held row;
any other is counted in `hidden` and never named. An end's held state is its current
status. The list and its count leave out a suggestion whose stored `held` column is set
unless the caller sees every held row, so any other caller lists a kept row's
suggestions once that column is cleared.

A suggestion with a `high` end is listed with neither that end's excerpt nor the
suggestion's reason or quote, which copy or paraphrase its text.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import as_aware_utc, naive_utc_now, to_naive_utc
from server.core.errors import ValidationError
from server.core.hashing import hash_text
from server.core.secrets_at_rest import open_sealed, seal
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, row_in_read_scope
from server.memory.api.models_suggestions import (
    MemorySuggestionsInput,
    MemorySuggestionsOutput,
    Suggestion,
)
from server.memory.app import capture_review
from server.memory.app.provenance import session_owner
from server.memory.domain import link_suggestions as domain
from server.memory.domain import record_kinds, trust
from server.memory.domain.temporal_sql import PROPOSED_STATUS, SERVED_STATUSES
from server.memory.store import link_suggestions as store
from server.memory.store import reads
from server.memory.store.rows import Identity, MemoryRow
from server.settings import settings

# A cursor's position is sealed: the last suggestion a page examined may be one the caller
# cannot read, and its fingerprint hashes that suggestion's keys.
_POSITION = "suggestions.cursor"


@dataclass(frozen=True, slots=True)
class _Shown:
    """A stored suggestion the caller may be shown, with its ends as read."""

    row: Mapping[str, Any]
    memory: MemoryRow
    target: MemoryRow | None


async def heads_in_scope(
    org: str, namespace: str, ids: Iterable[str], scope: ReadFilters, *, strong: bool = False
) -> dict[str, MemoryRow]:
    """The live head of each of `ids` inside `scope`, by id. A suggestion names its ends by
    id, so another identity's row at the same key never answers for one. A deleted row, a
    row no longer the head of its key and a row outside `scope` are absent."""
    heads = await reads.heads_by_ids(org, namespace, sorted(set(ids)), strong=strong)
    return {
        mid: head
        for mid, head in heads.items()
        if row_in_read_scope(scope, head.user_id, head.session_id)
    }


def _me() -> str | None:
    """The caller as a suggestion's owners name them: the person behind the credential.
    None on a server without sign-in, where every row is the one user's."""
    return session_owner() if settings.auth_actually_required() else None


def _live(row: MemoryRow | None, sha: str, held_seen: str | None) -> bool:
    """Whether a suggestion's end may be shown: read, at the revision the suggestion was
    made from, and served, or held for review where the caller sees the held row
    (`capture_review.visible_to`: None sees every held row)."""
    if row is None or row.content_sha256 != sha:
        return False
    if row.status in SERVED_STATUSES:
        return True
    return row.status == PROPOSED_STATUS and (held_seen is None or row.actor == held_seen)


def _end_ids(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    return [mid for r in rows for mid in (r["memory_id"], r["target_memory_id"]) if mid]


def _visible(
    rows: Sequence[Mapping[str, Any]],
    ends: Mapping[str, MemoryRow],
    held_seen: str | None,
    limit: int | None = None,
) -> tuple[list[_Shown], int]:
    """The rows whose ends may be shown, in order, up to `limit`, and how many rows were
    examined to find them."""
    shown: list[_Shown] = []
    examined = 0
    for r in rows:
        if limit is not None and len(shown) == limit:
            break
        examined += 1
        memory = ends.get(r["memory_id"])
        target = ends.get(r["target_memory_id"]) if r["target_memory_id"] else None
        if (
            memory is not None
            and _live(memory, r["memory_sha256"], held_seen)
            and (r["type"] == "kind" or _live(target, r["target_sha256"], held_seen))
        ):
            shown.append(_Shown(r, memory, target))
    return shown, examined


def _direction(s: _Shown) -> domain.Direction | None:
    """Which way a link runs from the row it is listed under; None for a kind suggestion."""
    if s.target is None:
        return None
    return "out" if s.row["memory_key"] == s.row["from_key"] else "in"


def _lacking_kinds(s: _Shown) -> list[tuple[MemoryRow, str]]:
    """The ends of an evidence link that do not hold the kind its relation joins, each with
    that kind; none for a kind suggestion or a structural link."""
    kinds = domain.EVIDENCE_KINDS.get(s.row["relation"])
    if kinds is None or s.target is None:
        return []
    ends = (s.memory, s.target) if _direction(s) == "out" else (s.target, s.memory)
    return [
        (end, kind)
        for end, kind in zip(ends, kinds, strict=True)
        if kind and end.memory_type != kind
    ]


def _said_by(r: Mapping[str, Any], me: str | None) -> tuple[str, bool]:
    """Who said the rows a suggestion rests on, and whether it was the caller: the caller
    when the caller's session captured them, else the first capture's writer; nobody when
    the assistant alone said them."""
    owners = list(r["owners"])
    if r["said_by"] == "assistant" or not owners:
        return "", False
    if me is not None and me in owners:
        return trust.subject_of(me), True
    return trust.subject_of(owners[0]), False


def _suggestion(s: _Shown, me: str | None, kind_rows: Sequence[Mapping[str, Any]]) -> Suggestion:
    r, memory, target = s.row, s.memory, s.target
    said_by_person, said_by_you = _said_by(r, me)
    # An end labelled `high` after the suggestion was made keeps its revision, so the
    # stored quote and reason may hold its words.
    high = memory.sensitivity == "high" or (target is not None and target.sensitivity == "high")
    state = record_kinds.state_of(target.memory_type, target.tags) if target is not None else None
    return Suggestion(
        id=r["id"],
        content_sha256=domain.content_sha256(r),
        type=r["type"],
        memory_key=r["memory_key"],
        memory_excerpt="" if memory.sensitivity == "high" else domain.excerpt(memory.value),
        suggested_kind=r["suggested_kind"],
        suggested_status=r["suggested_status"],
        relation=r["relation"],
        direction=_direction(s),
        target_key=r["target_key"],
        target_excerpt=""
        if target is None or target.sensitivity == "high"
        else domain.excerpt(target.value),
        target_kind=state.kind if state else "",
        target_status=state.status if state else "",
        target_set_aside=state.set_aside.reason if state and state.set_aside else "",
        reason="" if high else r["reason"],
        quote="" if high else r["quote"],
        said_by=r["said_by"],
        said_by_person=said_by_person,
        said_by_you=said_by_you,
        workstream=r["workstream"],
        held=memory.status == PROPOSED_STATUS,
        # A pending kind suggestion on the very row and revision the link needs a kind on.
        needs_kind=[
            k["id"]
            for end, kind in _lacking_kinds(s)
            for k in kind_rows
            if k["type"] == "kind"
            and k["suggested_kind"] == kind
            and k["memory_id"] == end.memory_id
            and k["memory_sha256"] == end.content_sha256
        ],
        suggested_at=as_aware_utc(r["suggested_at"]),
        expires_at=as_aware_utc(r["expires_at"]),
    )


def _cursor_scope(org: str, namespace: str, scope: ReadFilters) -> tuple[str, ...]:
    """What a cursor of this list is bound to: the op, the namespace and the caller's read
    scope. A cursor sent with other filters reads on from the same point under them."""
    return (
        "memory.suggestions",
        org,
        namespace,
        scope.scope,
        scope.user_id or "",
        scope.session_id or "",
    )


def _cursor(bound: tuple[str, ...], row: Mapping[str, Any]) -> str:
    """The cursor that reads on after `row`: its `suggested_at` and fingerprint, sealed."""
    at = as_aware_utc(row["suggested_at"]).isoformat()
    return encode_bound_key(bound, seal(_POSITION, json.dumps([at, hash_text(row["fingerprint"])])))


def _after(cursor: str, bound: tuple[str, ...]) -> tuple[datetime, str] | None:
    """The position (`suggested_at`, fingerprint) a cursor of this list names. The cursor
    MAC and the seal are both keyed by the root secret, so a position that opens is one
    `_cursor` wrote."""
    if not cursor:
        return None
    try:
        position = open_sealed(_POSITION, decode_bound_key(cursor, bound))
    except ValidationError:
        position = None
    if position is None:
        raise ValidationError(
            "cursor is not one memory.suggestions answered for this request; read the first "
            "page without it",
            reason="bad_cursor",
        )
    at, fingerprint = json.loads(position)
    return to_naive_utc(datetime.fromisoformat(at)), fingerprint


async def _listed(
    org: str, namespace: str, shown: Sequence[_Shown], me: str | None, now: datetime
) -> list[Suggestion]:
    """`shown` as the answer lists them, with `needs_kind` filled from one read of the kind
    suggestions on the ends that lack a kind, whichever keys the caller asked for. No
    statement when no end lacks one."""
    lacking = sorted({end.memory_key for s in shown for end, _ in _lacking_kinds(s)})
    kind_rows = await store.pending_for_keys(org, namespace, lacking, now=now, kinds_only=True)
    return [_suggestion(s, me, kind_rows) for s in shown]


async def _readable_keys(
    org: str, namespace: str, keys: list[str], scope: ReadFilters
) -> list[str]:
    """Those of `keys` that hold a row inside `scope`."""
    anyone = Identity(org=org, namespace=namespace, agent="*", user_id="*", session_id="*")
    return sorted({r.memory_key for r in await reads.get_many_by_keys(anyone, keys, scope=scope)})


async def list_page(
    org: str, namespace: str, input: MemorySuggestionsInput
) -> MemorySuggestionsOutput:
    """One page of the pending suggestions the filters match, newest first, with their
    whole count; or the count alone. The page scans at most `LIST_SCAN` stored
    suggestions, and its cursor reads on after the last one it examined, so a caller who
    cannot read most ends still moves through the list."""
    now = naive_utc_now()
    scope = request_scope()
    me = _me()
    held_seen = await capture_review.visible_to(org, namespace)
    keys: list[str] = []
    if input.memory_keys:
        # A key the caller cannot read counts nothing, as a missing one does.
        keys = await _readable_keys(org, namespace, sorted(set(input.memory_keys)), scope)
        if not keys:
            return MemorySuggestionsOutput()
    filters: dict[str, Any] = {
        "now": now,
        "owner": me if input.mine else None,
        "since": to_naive_utc(input.since),
        "keys": keys,
        "workstream": input.workstream,
        # A held row's suggestions are read only for who sees every held row.
        "include_held": held_seen is None,
    }
    if input.count_only:
        return MemorySuggestionsOutput(total=await store.pending_count(org, namespace, **filters))
    bound = _cursor_scope(org, namespace, scope)
    rows = await store.pending_page(
        org, namespace, **filters, after=_after(input.cursor, bound), scan=domain.LIST_SCAN
    )
    total, ends = await asyncio.gather(
        store.pending_count(org, namespace, **filters),
        heads_in_scope(org, namespace, _end_ids(rows), scope),
    )
    shown, examined = _visible(rows, ends, held_seen, input.limit)
    more = examined < len(rows) or len(rows) == domain.LIST_SCAN
    last = rows[examined - 1] if more else None
    return MemorySuggestionsOutput(
        suggestions=await _listed(org, namespace, shown, me, now),
        total=total,
        next_cursor="" if last is None else _cursor(bound, last),
        hidden=examined - len(shown),
    )


async def pending_for_keys(org: str, namespace: str, keys: Sequence[str]) -> list[Suggestion]:
    """The live pending suggestions naming one of `keys` at either end that the caller may
    be shown, newest first, as the store's key read answers them. Any other is left out
    uncounted: the chain read counts the rows the caller cannot read itself."""
    now = naive_utc_now()
    rows = await store.pending_for_keys(org, namespace, keys, now=now)
    if not rows:
        return []
    held_seen = await capture_review.visible_to(org, namespace)
    ends = await heads_in_scope(org, namespace, _end_ids(rows), request_scope())
    return await _listed(org, namespace, _visible(rows, ends, held_seen)[0], _me(), now)
