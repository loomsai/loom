"""Cell actions over the ordinary signing, revocation and global refusal owners.

Each action calls the owner the CLI or the op calls; the route runs it inside the one
bounded context (`cell_admin_routes.bounded`)."""

from __future__ import annotations

from typing import Any

from server.auth import keyring, subject_revocation
from server.auth.context import current_auth
from server.core.ch import get_client
from server.insights.api.models_cell_admin import (
    CellBlacklistGlobalAddInput,
    CellBlacklistGlobalListInput,
    CellSigningKeysListInput,
    CellSigningKeysRetireInput,
    CellSigningKeysRotateInput,
    CellSubjectRevokeInput,
)
from server.insights.app.cell_admin_actions import shown
from server.memory.api.models_blacklist import BlacklistAddInput, BlacklistListInput
from server.memory.app import blacklist
from server.observability import audit

# The characters of a listed pattern's reason and author.
REASON_CHARS = 512
AUTHOR_CHARS = 256


def _subject() -> str:
    auth = current_auth()
    if auth is None:
        raise ValueError("an authenticated cell administrator is required")
    return auth.subject


def _time(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


async def signing_keys_list(input: CellSigningKeysListInput) -> dict[str, Any]:
    rows = await keyring.listing(ch=get_client())
    return {
        "keys": [
            {
                "kid": row["kid"],
                "algorithm": row["algorithm"],
                "created_at": row["created_at"].isoformat(),
                "activate_at": row["activate_at"].isoformat(),
                "retired_at": _time(row["retired_at"]),
            }
            for row in rows
        ]
    }


async def signing_keys_rotate(input: CellSigningKeysRotateInput) -> dict[str, Any]:
    # `check_arguments` made the refusals `loom signing-key rotate` makes before the started
    # audit: a change since is unsettled.
    key = await keyring.rotate(input.algorithm, activate_in_s=input.activate_in, ch=get_client())
    return {"kid": key.kid, "algorithm": key.algorithm, "activate_at": key.activate_at.isoformat()}


async def signing_keys_retire(input: CellSigningKeysRetireInput) -> dict[str, Any]:
    # `check_arguments` found the key and a signer left before the started audit: a change
    # since is unsettled.
    if not await keyring.retire(input.kid, ch=get_client()):
        raise ValueError(f"no signing key {input.kid!r}")
    return {"kid": input.kid, "retired": True}


async def blacklist_global_list(input: CellBlacklistGlobalListInput) -> dict[str, Any]:
    # One more than shown says whether more rows exist.
    listed = await blacklist.handle_blacklist_list(
        BlacklistListInput(org="*", namespace="*", scope="global", limit=input.limit + 1)
    )
    rows = []
    for row in listed.rows[: input.limit]:
        reason, reason_truncated = shown(row.reason, REASON_CHARS)
        created_by, created_by_truncated = shown(row.created_by, AUTHOR_CHARS)
        rows.append(
            {
                "pattern_id": row.pattern_id,
                "pattern": row.pattern,
                "pattern_type": row.pattern_type,
                "reason": reason,
                "reason_truncated": reason_truncated,
                "created_by": created_by,
                "created_by_truncated": created_by_truncated,
                "hit_count": row.hit_count,
                "last_hit_at": _time(row.last_hit_at),
                "created_at": row.created_at.isoformat(),
            }
        )
    return {"rows": rows, "truncated": len(listed.rows) > input.limit}


async def blacklist_global_add(input: CellBlacklistGlobalAddInput) -> dict[str, Any]:
    result = await blacklist.add(
        BlacklistAddInput(
            org="*",
            namespace="*",
            scope="global",
            pattern=input.pattern,
            pattern_type=input.pattern_type,
            reason=input.reason,
        ),
        input.pattern_id,
    )
    # The audit the op's transport writes for blacklist.add, which this route bypasses.
    confirmed = await audit.emit_strict(
        "blacklist.add",
        org="-",
        namespace="-",
        actor=_subject(),
        subject={
            "pattern_id": result.pattern_id,
            "scope": "global",
            "command_digest": input.context.command_digest,
            "confirmed": True,
        },
    )
    if not confirmed:
        raise ValueError("the blacklist audit was not confirmed")
    return {"pattern_id": result.pattern_id, "created_at": result.created_at.isoformat()}


async def subject_revoke(input: CellSubjectRevokeInput) -> dict[str, Any]:
    by = _subject()
    row, kept = await subject_revocation.record(input.subject, by=by, reason=input.reason)
    # The revocation is in force from here: any failure, the action deadline included,
    # leaves the client's outcome unsettled, and running the command again finishes it.
    result = await subject_revocation.finish(input.subject, row, kept, by=by, org="-")
    if not result.outright:
        raise ValueError("the subject revocation is not yet in force outright")
    return {
        "subject": input.subject,
        "recorded": True,
        "already_revoked": result.kept,
        "outright": result.outright,
        "cutoff": _time(result.cutoff),
        "sessions": result.sessions,
        "tokens": result.tokens,
    }
