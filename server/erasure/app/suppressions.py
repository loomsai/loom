"""`erasure.suppressions_list` and `erasure.suppressions_remove`: the words a speaker
erasure keeps out of a namespace's later writes, and taking an entry away so those writes
store the person's turns again (docs/architecture/speaker-erasure.md#words-kept-out).

An entry is told apart without an identifier: its id, erasure, date, reference and counts,
and its erasure's requester only for a caller who may read that erasure.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from server.auth import context as auth_context
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.errors import NotFoundError, ValidationError
from server.erasure.api.models_speaker import (
    ErasureSuppressionsListInput,
    ErasureSuppressionsListOutput,
    ErasureSuppressionsRemoveInput,
    ErasureSuppressionsRemoveOutput,
    SuppressionEntryOut,
    SuppressionIdentifierCounts,
)
from server.erasure.app.speaker_authz import visible_scopes
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import ledger
from server.erasure.store import speaker_suppressions as store
from server.memory.app.provenance import writer_actor

RETURNS = (
    "Documents already rewritten stay as they are. Later syncs of meetings and threads "
    "that Zoom, Google Drive or Slack still has, and new uploads, will include this "
    "person's turns again."
)
_NO_DROPS = store.Dropped(0, 0, 0, None)


async def handle_erasure_suppressions_list(
    input: ErasureSuppressionsListInput,
) -> ErasureSuppressionsListOutput:
    """One page of the namespace's active entries, newest first; the cursor is bound to
    the namespace and to the email's hash, so it pages no other list."""
    email_hash = person_hash(input.org, "email", input.person_email) if input.person_email else ""
    scope = ("erasure.suppressions_list", input.org, input.namespace, email_hash)
    after = decode_bound_cursor(input.cursor, scope) if input.cursor else None
    read = await store.page(
        input.org, input.namespace, limit=input.limit + 1, after=after, email_hash=email_hash
    )
    rows = read[: input.limit]
    dropped = await store.dropped_counts(input.org, input.namespace, [r["entry_id"] for r in rows])
    requesters = await _requesters(input.org, {r["erasure_id"] for r in rows})
    next_cursor = None
    if len(read) > input.limit:
        next_cursor = encode_bound_cursor(scope, rows[-1]["created_at"], rows[-1]["entry_id"])
    return ErasureSuppressionsListOutput(
        entries=[_entry_out(r, dropped.get(r["entry_id"], _NO_DROPS), requesters) for r in rows],
        next_cursor=next_cursor,
    )


async def _requesters(org: str, erasure_ids: Collection[str]) -> dict[str, str]:
    """The requester of each erasure the caller may read, by `saga_visible`'s rule as
    `erasure.status` applies it: one ledger read, then the page's scopes decided together
    (`visible_scopes`: one view read, at most one `row_in_scope` per namespace)."""
    if not erasure_ids:
        return {}
    sagas = await ledger.speaker_requesters(org, sorted(erasure_ids))
    auth = auth_context.current_auth()
    if auth is None:
        return {e: requester for e, (requester, _) in sagas.items()}
    scopes = {e: tuple(sorted(namespaces)) for e, (_, namespaces) in sagas.items()}
    visible = await visible_scopes(auth, org, set(scopes.values()))
    return {e: requester for e, (requester, _) in sagas.items() if scopes[e] in visible}


def _entry_out(
    row: Mapping[str, Any],
    dropped: store.Dropped,
    requesters: Mapping[str, str],
) -> SuppressionEntryOut:
    counts = SuppressionIdentifierCounts.model_validate_json(row["counts"])
    return SuppressionEntryOut(
        entry_id=row["entry_id"],
        identifiers=counts.model_copy(update={"upstream_ids": int(row["upstream_ids"])}),
        erasure_id=row["erasure_id"],
        reference=row["reference"],
        created_at=row["created_at"],
        requester=requesters.get(row["erasure_id"], ""),
        turns_dropped=dropped.turns,
        comments_dropped=dropped.comments,
        documents_dropped=dropped.documents,
        last_dropped_at=dropped.last,
        retitle_later=bool(row["retitle_later"]),
    )


async def handle_erasure_suppressions_remove(
    input: ErasureSuppressionsRemoveInput,
) -> ErasureSuppressionsRemoveOutput:
    """Mark the entry removed: the next discussion write whose gate opens stores the
    person's turns again. Documents already rewritten stay rewritten, and the erasure's
    waits on legal holds still finish on release (the release reads an entry in any
    state)."""
    if input.confirm != input.entry_id:
        raise ValidationError(
            f"{RETURNS} Type the entry id in confirm to remove it.", code="CONFIRM_REQUIRED"
        )
    row = await store.entry(input.org, input.namespace, input.entry_id)
    if row is None:
        raise NotFoundError("entry not found")
    if row["state"] == "removed":
        return ErasureSuppressionsRemoveOutput(removed=False, returns=RETURNS)
    await store.mark_removed(input.org, input.namespace, row, by=writer_actor())
    return ErasureSuppressionsRemoveOutput(removed=True, returns=RETURNS)


__all__ = [
    "RETURNS",
    "handle_erasure_suppressions_list",
    "handle_erasure_suppressions_remove",
]
