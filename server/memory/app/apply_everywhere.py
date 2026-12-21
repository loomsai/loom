"""memory.apply_everywhere: a memory kept for one session, branch or person made to apply
everywhere (Revise), and the undo that gives it back the scope the last one removed.

Both write a new version through memory.update_by_id's revision path, which checks
`if_match_sha256`, the lock, the expiry, conflicts (a pinned everywhere memory the new
version contradicts refuses it, 409 PINNED_CONFLICT), the blacklist and the namespace's
review rule, and writes the hash-only audit row. The write is conditional on the version
the answer was decided on (a change since, of the tags alone included, answers 409), and
keeps the row's char cap. The version drops the scope tags and keeps the provenance
(`fact_scope.kept_tags`). An undo writes the previous version's tags back, only while the
two newest versions are live versions of one memory that differ in their scope tags alone.
"""

from __future__ import annotations

from typing import Literal

import server.memory.store as memory_repo
from server.auth.authz import row_in_scope
from server.core import request_work
from server.core.ch import get_client, sequential_reads
from server.core.errors import ValidationError
from server.identity.app.policy_gate import gate_row
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import (
    MemoryApplyEverywhereInput,
    MemoryApplyEverywhereOutput,
    MemoryUpdateByIdInput,
    MemoryUpdateByIdOutput,
    MemoryUpdateInput,
)
from server.memory.app.id_namespace import namespace_for_id
from server.memory.app.search import pg_validation
from server.memory.app.update import (
    ambiguous_key,
    live_rows_for_key,
    revise_fetched_row,
    revised_tags,
)
from server.memory.domain import fact_scope
from server.memory.store import pg_memory
from server.memory.store.rows import MemoryRow
from server.operations.base import Role

_OP = "memory.apply_everywhere"

# Why an undo writes nothing; "" when it writes.
UndoRefusal = Literal["", "history_behind", "nothing_to_undo"]


async def _resolve(input: MemoryApplyEverywhereInput) -> MemoryRow | None:
    """The live head the call names, in a namespace the caller can write; None for one it
    cannot, as for a missing one. A key live under several writers is refused (409
    AMBIGUOUS_KEY, listing them). The check that admits the caller names the namespace of
    the call's ledger row: by id the one that holds the id, by key the one the call
    names."""
    if input.memory_id:
        namespace = await namespace_for_id(input.org, input.memory_id, Role.WRITER, strong=True)
        memory_id = input.memory_id
    else:
        if not await row_in_scope(input.org, input.namespace, Role.WRITER, files_row=True):
            return None
        rows = await live_rows_for_key(
            MemoryUpdateInput(
                org=input.org,
                namespace=input.namespace,
                memory_key=input.memory_key,
                agent=input.agent,
                user_id=input.user_id,
                session_id=input.session_id,
            ),
            get_client(),
        )
        if len(rows) > 1:
            raise ambiguous_key(
                input.memory_key, input.namespace, rows, other=", or memory_id with one of the ids"
            )
        namespace = input.namespace if rows else None
        memory_id = str(rows[0]["memory_id"]) if rows else ""
    if namespace is None:
        return None
    return await memory_repo.get_by_id(
        memory_id,
        org=input.org,
        namespace=namespace,
        fresh=True,
        strong=True,  # the head feeds a write
        scope=WHOLE_NAMESPACE,
    )


async def _undo_tags(head: MemoryRow) -> tuple[list[str], UndoRefusal]:
    """The tags an undo writes back, and why there is no undo: the history's newest version
    is not the head yet (`history_behind`), or the head is not an apply everywhere of the
    version before it (`nothing_to_undo`). The history lists every version of the key under
    the head's identity, a deleted memory's included, so the version before must be a live
    version of the same memory. The two versions are read with the head's reach
    (`WHOLE_NAMESPACE`), not through memory.history, whose read scope, guards and audit are
    for the text it serves: an undo serves none."""
    # Under the Postgres authority, once ClickHouse holds the namespace's committed rows.
    await pg_validation.admit(head.org, [head.namespace], owed=pg_memory.MEMORY_ROW)
    with sequential_reads():  # the versions decide a write
        rows = await memory_repo.list_history(
            memory_repo.Identity(
                org=head.org,
                namespace=head.namespace,
                agent=head.agent,
                user_id=head.user_id,
                session_id=head.session_id,
            ),
            head.memory_key,
            limit=2,
            scope=WHOLE_NAMESPACE,
        )
    if not rows or rows[0].version != head.version:
        return [], "history_behind"
    newest, before = rows[0], rows[1] if len(rows) > 1 else None
    if (
        before is None
        or before.tombstoned_at is not None
        or before.memory_id != newest.memory_id
        or fact_scope.is_scoped(newest.tags)
        or not fact_scope.is_scoped(before.tags)
        or sorted(revised_tags(fact_scope.kept_tags(before.tags)))
        != sorted(revised_tags(newest.tags))
        or before.value != newest.value  # the stored text the content hash is taken of
    ):
        return [], "nothing_to_undo"
    return list(before.tags), ""


def _not_found(by_id: bool) -> MemoryApplyEverywhereOutput:
    """The op's answer for a memory that is not there. `by_id` it is the answer for an id
    no namespace holds, so the call's ledger row names no namespace the lookup noted
    (`request_work.drop_row_namespace`). By key the row stays in the namespace the
    handler's check admitted the caller on, whether or not the key exists there."""
    if by_id:
        request_work.drop_row_namespace()
    return MemoryApplyEverywhereOutput(applied=False, reason="not_found")


def _answer(
    out: MemoryUpdateByIdOutput, head: MemoryRow, tags: list[str], *, by_id: bool
) -> MemoryApplyEverywhereOutput:
    """The op's answer for the revision `out` that wrote `tags` over `head`, of a call
    that named the memory `by_id` or by key."""
    if not out.updated:
        return _not_found(by_id)
    before, branch_before = fact_scope.wire_of(head.tags)
    after, branch_after = fact_scope.wire_of(tags)
    return MemoryApplyEverywhereOutput(
        applied=True,
        memory_id=str(head.memory_id),
        memory_key=head.memory_key,
        namespace=head.namespace,
        scope_before=before,
        scope_after=after,
        # one of the two is scoped: the scope removed or the one restored
        fact_branch=branch_before or branch_after,
        new_version=out.new_version,
        content_sha256=out.content_sha256,
        conflict_verdict=out.conflict_verdict,
        duplicate_of=out.duplicate_of,
    )


async def handle_memory_apply_everywhere(
    input: MemoryApplyEverywhereInput,
) -> MemoryApplyEverywhereOutput:
    """Apply a scoped memory everywhere, or with `undo` restore the scope the last apply
    everywhere removed. `namespace` is read only with `memory_key` (MCP fills a default
    one into every call)."""
    by_id = bool(input.memory_id) and not input.memory_key
    by_key = not input.memory_id and bool(input.namespace and input.memory_key)
    if not (by_id or by_key):
        raise ValidationError(
            f"{_OP}: name the memory by memory_id, or by namespace and memory_key"
        )
    head = await _resolve(input)
    if head is None:
        return _not_found(by_id)
    await gate_row("memory.apply_everywhere")
    scope, branch = fact_scope.wire_of(head.tags)
    unchanged = MemoryApplyEverywhereOutput(
        applied=False,
        memory_id=str(head.memory_id),
        memory_key=head.memory_key,
        namespace=head.namespace,
        scope_before=scope,
        scope_after=scope,
        fact_branch=branch,
    )
    if input.undo:
        tags, refused = await _undo_tags(head)
        if refused:
            return unchanged.model_copy(update={"reason": refused})
    elif fact_scope.is_scoped(head.tags):
        tags = fact_scope.kept_tags(head.tags)
    else:
        return unchanged.model_copy(update={"reason": "not_scoped"})
    out = await revise_fetched_row(
        MemoryUpdateByIdInput(
            org=input.org,
            memory_id=str(head.memory_id),
            tags=tags,
            if_match_sha256=input.if_match_sha256,
            char_limit=head.char_limit,  # None would drop the row's cap
        ),
        head,
        op=_OP,
    )
    return _answer(out, head, tags, by_id=by_id)
