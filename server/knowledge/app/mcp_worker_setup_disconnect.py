"""A collection member disconnects their own worker accounts on one profile.

The disconnect has two halves that fail apart. Loom's half is the account row: revoked
in one authority transaction, after which no read, frame or link check uses the account
(`CurrentRead`, `fence_live_delivery`), whatever the worker does. The worker's half is
the token in its secret mount, asked for only after that transaction has committed and
answered as a word the caller can act on. A disconnect is not an erasure: no stored copy
is deleted and no source is retired.

The accounts are read by the caller's own verified subject, so no input names a person
or a connection."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Literal

from server.auth.context import current_auth
from server.core.ch import sequential_reads
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import WorkerDisconnectInput, WorkerDisconnectOutput
from server.knowledge.app.mcp_worker_approval import (
    WorkerSetupRefused,
    namespace_erasing,
    require_worker_member,
    write_origin,
)
from server.knowledge.app.mcp_worker_credentials import WorkerCredential, revoke_at_worker
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.store import pg_mcp_worker_enrollment as accounts
from server.knowledge.store import pg_worker_row_lock as row_lock
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy
from server.knowledge.store.sources import reads_through

if TYPE_CHECKING:
    from asyncpg import Connection

    from server.auth.jwt import AuthInfo

log = logging.getLogger(__name__)

# not a setting: one call's lock and worker work; a later call takes the rest
_ACCOUNTS_PER_CALL = 32
# not a setting: bounds the whole worker loop inside the op's latency budget
_WORKER_SECONDS = 10.0

type _Found = list[tuple[accounts.AccountKey, int]]


async def handle_worker_disconnect(input: WorkerDisconnectInput) -> WorkerDisconnectOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerDisconnectOutput(status="denied")
        try:
            subject = await require_worker_member(auth, input.org, input.namespace)
        except WorkerSetupRefused:
            return WorkerDisconnectOutput(status="denied")
        # Routes run only under the Postgres authority, fixed for the process.
        routes = current_routes()
        if routes is None:
            return WorkerDisconnectOutput(status="unavailable")
        try:
            async with row_lock.scope_transaction(input.org, input.namespace) as conn:
                # The erasure revokes and deletes the collection's accounts itself.
                if await namespace_erasing(conn, input.org, input.namespace):
                    return WorkerDisconnectOutput(status="denied")
                found, more = await _revoke_on(conn, input, subject, auth)
        except WorkerRowBusy:
            return WorkerDisconnectOutput(status="overloaded")
        # The revocation is committed and no Postgres connection is held: a read is
        # refused from here on, whether or not the worker ever answers.
        copies = await _copies(input, found)
        until = asyncio.get_running_loop().time() + _WORKER_SECONDS
        # Every account found, revoked by this call or an earlier one: asking again is
        # what completes a call that answered `pending`.
        words = [
            await revoke_at_worker(routes, account, generation, until=until)
            for account, generation in found
        ]
    if "unreached" in words:
        # Outside the private scope, which drops every record: the id and nothing else.
        log.warning("worker_credential_unreached worker_id=%s", input.worker_id)
    return WorkerDisconnectOutput(
        status="ok", accounts=len(found), credential=_credential(words, more), copies=copies
    )


async def _revoke_on(
    conn: Connection, input: WorkerDisconnectInput, subject: str, auth: AuthInfo
) -> tuple[_Found, bool]:
    """Revoke the caller's active accounts on the profile, up to the call's bound, each
    at the generation read under its lock. The accounts found, active or not, each with
    its stored generation, and whether an active one is left for the next call."""
    rows = await accounts.accounts_of(
        conn,
        input.org,
        input.namespace,
        subject,
        input.worker_id,
        input.profile_digest,
        limit=_ACCOUNTS_PER_CALL + 1,
    )
    found: _Found = []
    for connection_id, generation, active in rows[:_ACCOUNTS_PER_CALL]:
        key = accounts.AccountKey(
            input.org,
            input.namespace,
            subject,
            input.worker_id,
            input.profile_digest,
            connection_id,
        )
        if active:
            # An enrollment may have moved the generation since the list was read, and
            # the revocation matches the exact one.
            await accounts.lock_account(conn, key)
            current = await accounts.reader_account_on(
                conn, input.org, input.namespace, subject, input.worker_id, connection_id, lock=True
            )
            if current is not None:
                generation = current[1].generation
                if current[1].active:
                    await accounts.revoke_account(
                        conn, key, generation=generation, origin=write_origin(auth)
                    )
        found.append((key, generation))
    # Active rows sort first, so the next call finds an active row past the bound.
    more = len(rows) > _ACCOUNTS_PER_CALL and rows[_ACCOUNTS_PER_CALL][2]
    return found, more


async def _copies(input: WorkerDisconnectInput, found: _Found) -> Literal["kept", "none"]:
    """Whether an active source of the collection reads through one of the accounts."""
    if not found:
        return "none"
    connections = [str(account.connection_id) for account, _generation in found]
    # The read must see every replica's commits.
    with sequential_reads():
        reads = await reads_through(input.org, input.namespace, connections)
    return "kept" if reads else "none"


def _credential(
    words: list[WorkerCredential], more: bool
) -> Literal["deleted", "kept", "pending", "none"]:
    """The one word for the accounts found: `pending` while the worker has not confirmed
    every one, or an active account is left; else `kept` when any credential is the
    operator's to remove; else `deleted`."""
    if not words:
        return "none"
    if more or "pending" in words:
        return "pending"
    if "kept" in words or "unreached" in words:
        return "kept"
    return "deleted"
