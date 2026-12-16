"""Ask a source worker to delete the credential of an account Loom has revoked.

Loom's half of a revocation is its own account row, written before this is called. The
worker's half is the token in its secret mount, which only the worker can delete and
which may be out of reach: an answer that is not exactly the expected one is `pending`,
never `deleted`.

An erasure asks before it deletes its account rows, which are the only record of where
a token is: `revoke_for_owner`, `revoke_for_namespaces` and an org's deletion's
`revoke_for_org` delete each row once its worker has confirmed and raise a retryable
error while one is unconfirmed.

A person's link that did not complete within its deadline is undone the same way, by a
pass over the rows of every org (`undo_expired_links`)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from server.core.diagnostics import private_work
from server.core.errors import OverloadedError
from server.knowledge.app.mcp_worker_authorize import admitted, delete_unlinked
from server.knowledge.app.mcp_worker_enrollment import (
    AuthorizationBinding,
    EnrollmentRefused,
    issue_authorization_grant,
)
from server.knowledge.app.mcp_worker_read import WorkerReadRefused
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.store import pg_mcp_worker_enrollment as enrollment
from server.settings import settings
from server.workers import pass_context

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from uuid import UUID

    from server.knowledge.app.mcp_worker_routes import WorkerRoutes
    from server.knowledge.store.pg_mcp_worker_enrollment import AccountKey

log = logging.getLogger(__name__)

# `unreached`: the routes file no longer names the worker or the profile, so the
# credential is the operator's to remove.
type WorkerCredential = Literal["deleted", "kept", "pending", "unreached"]


class _RevokeAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    status: Literal["ok"]
    credential: Literal["deleted", "kept"]


async def revoke_at_worker(
    routes: WorkerRoutes, account: AccountKey, generation: int, *, until: float
) -> WorkerCredential:
    """What became of `account`'s credential on its worker. The grant names the owner,
    organization and generation of Loom's account row. A worker that answers
    `overloaded` is asked again with a fresh grant until the loop time `until`; any
    other refusal, shape or transport failure is `pending`. Never raises for a worker
    failure, and holds no Postgres connection."""
    with private_work():
        channel = routes.get(account.worker_id)
        profile = routes.profile(account.worker_id, account.org, account.profile_digest)
        if channel is None or profile is None:
            return "unreached"
        # Every record of a profile no person authorizes is the operator's.
        if not profile.person_authorization:
            return "kept"
        signer = routes.grant_signer(account.worker_id)
        if signer is None or asyncio.get_running_loop().time() >= until:
            return "pending"
        issuer, key = signer

        async def ask() -> bytearray:
            binding = AuthorizationBinding(
                account.org,
                account.requester,
                account.worker_id,
                account.profile_digest,
                uuid4(),
                account.connection_id,
                generation,
            )
            grant = issue_authorization_grant(binding, "authorize_revoke", issuer=issuer, key=key)
            return await channel.request_authorization(account.worker_id, "authorize_revoke", grant)

        try:
            async with asyncio.timeout_at(until):
                answer = await admitted(ask, until)
            return _RevokeAnswer.model_validate_json(answer).credential
        except (WorkerReadRefused, EnrollmentRefused, ValidationError, TimeoutError):
            return "pending"


@dataclass(frozen=True)
class Revoked:
    # The connections whose worker answered that the token is deleted or was never its
    # to delete.
    confirmed: tuple[UUID, ...]
    # Accounts no worker can be asked about: the record is the operator's.
    skipped: int
    # Accounts whose worker did not confirm, or was not asked before the bound.
    pending: int


# not a setting: what an owner pass keeps of its caller's window to end with its own error
_WINDOW_MARGIN_S = 1.0
# not a setting: the links one pass undoes, oldest first; the next pass takes the rest
_LINKS_PER_PASS = 32
# not a setting: how long one link's worker is asked, as the finish's own cleanup asks
_UNDO_SECONDS = 3.0


class CleanupIncomplete(OverloadedError):
    """An account is left unconfirmed: the caller runs the cleanup again."""


class CleanupProgressed(CleanupIncomplete):
    """A bounded pass deleted rows and left more: the next pass continues."""


def _incomplete(*, progressed: bool = False) -> CleanupIncomplete:
    kind = CleanupProgressed if progressed else CleanupIncomplete
    return kind("worker-credential cleanup is incomplete; retry", retry_after_s=1)


def _loaded_routes() -> WorkerRoutes | None:
    """The routes this process holds; None in a deployment with no routes file, which
    has no worker to ask. Routes that are configured and not loaded in this process (it
    is starting or stopping) raise the retryable error."""
    routes = current_routes()
    if routes is None and settings.knowledge_source_worker_routes_file:
        raise _incomplete()
    return routes


async def revoke_accounts(rows: Sequence[tuple[AccountKey, int]], *, until: float) -> Revoked:
    """Ask each account's worker, one after another, to delete its token, until the loop
    time `until`. An account on a profile no person authorizes, or whose worker or
    profile the routes file no longer names, is skipped without a call. Routes that are
    configured and not loaded in this process raise the retryable error and ask nobody;
    a deployment with no routes file skips every row."""
    routes = _loaded_routes()
    if routes is None:
        return Revoked((), len(rows), 0)
    confirmed: list[UUID] = []
    unreached: set[UUID] = set()
    skipped = pending = 0
    for account, generation in rows:
        profile = routes.profile(account.worker_id, account.org, account.profile_digest)
        if profile is not None and not profile.person_authorization:
            skipped += 1  # `kept` without a call: nothing was confirmed by a worker
            continue
        # Past `until` it answers `pending` without a call.
        word = await revoke_at_worker(routes, account, generation, until=until)
        if word == "unreached":
            unreached.add(account.worker_id)
            skipped += 1
        elif word == "pending":
            pending += 1
        else:
            confirmed.append(account.connection_id)
    for worker_id in sorted(unreached, key=str):
        log.warning("worker_credential_unreached worker_id=%s", worker_id)
    return Revoked(tuple(confirmed), skipped, pending)


async def _revoke_pages(
    org: str,
    page: Callable[[UUID | None], Awaitable[list[tuple[AccountKey, int]]]],
    *,
    before: int | None,
    until: float,
) -> int:
    """Revoke the accounts `page` reads, a page at a time in connection order, deleting
    each confirmed page's rows at once: a retry asks only about the accounts not yet
    confirmed, so an erasure of any size completes over retries. The number of rows
    deleted; the retryable error when an account is left unconfirmed, as
    `CleanupProgressed` when the pass deleted rows."""
    loop = asyncio.get_running_loop()
    removed = pending = 0
    after: UUID | None = None
    while rows := await page(after):
        revoked = await revoke_accounts(rows, until=until)
        removed += await enrollment.delete_accounts(org, revoked.confirmed, before=before)
        pending += revoked.pending
        if revoked.pending and loop.time() >= until:
            break
        after = rows[-1][0].connection_id
    if pending:
        raise _incomplete(progressed=removed > 0)
    return removed


async def revoke_for_owner(org: str, subject: str, *, before: int | None, until: float) -> int:
    """Revoke at their workers, then delete, the accounts an owner erasure deletes: those
    `subject` holds in the org, last written before the cutoff `before` when given. An
    account written at or after it is neither asked about nor deleted. `until` is the
    loop time the caller's window ends: the asking stops `_WINDOW_MARGIN_S` before it, or
    halfway through a shorter window, so an unconfirmed account raises the retryable
    error and not the window's `TimeoutError`."""

    async def page(after: UUID | None) -> list[tuple[AccountKey, int]]:
        return await enrollment.accounts_of_owner(org, subject, before=before, after=after)

    left = until - asyncio.get_running_loop().time()
    margin = min(_WINDOW_MARGIN_S, left / 2)
    return await _revoke_pages(org, page, before=before, until=until - margin)


# How long the namespace step asks the workers, and the least an org's deletion asks them
# about one org.
REVOKE_WAIT_S = 30.0  # not a setting: well inside a request and a worker pass


async def revoke_for_namespaces(org: str, namespaces: Sequence[str], *, wait_s: float) -> int:
    """Revoke at their workers, then delete, every account of the named collections,
    asking for at most `wait_s` seconds."""

    async def page(after: UUID | None) -> list[tuple[AccountKey, int]]:
        return await enrollment.accounts_in(org, namespaces, after=after)

    until = asyncio.get_running_loop().time() + wait_s
    return await _revoke_pages(org, page, before=None, until=until)


async def undo_expired_links() -> int:
    """Undo the links, of every org, whose deadline has passed: a finish that wrote the
    account's row before it sent the worker the code and neither linked the account nor
    removed the row. Each is undone as that finish undoes it (`delete_unlinked`): the
    worker is asked to delete the connection's token, and the row is removed once the
    worker answered `deleted` or a `worker_account.orphaned` audit row names the
    connection. A row whose audit row was not written stays for the next pass. The
    number of links read.

    The rows are read first: a pass with none asks for no routes and succeeds. With
    rows, routes that are configured and not loaded raise the retryable error and
    nothing is asked or written; a deployment with no routes file has nobody to ask, so
    each row is recorded and removed. It links no account: a link needs the caller's
    standing, read from the caller's own token."""
    with private_work():
        rows = await enrollment.expired_links(limit=_LINKS_PER_PASS)
        if not rows:
            return 0
        _loaded_routes()  # raises while configured routes are not loaded
        loop = asyncio.get_running_loop()
        for account, origin in rows:
            pass_context.check_stop()
            await delete_unlinked(account, loop.time() + _UNDO_SECONDS, origin)
        return len(rows)


async def revoke_for_org(org: str, *, wait_s: float) -> int:
    """Revoke at their workers, then delete, every account of the org, asking for at most
    `wait_s` seconds: an org's deletion."""

    async def page(after: UUID | None) -> list[tuple[AccountKey, int]]:
        return await enrollment.accounts_of_org(org, after=after)

    until = asyncio.get_running_loop().time() + wait_s
    return await _revoke_pages(org, page, before=None, until=until)
