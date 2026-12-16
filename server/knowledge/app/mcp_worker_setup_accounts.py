"""Show a collection member the worker profiles they can link an account on, and their own.

A page lists, in (worker_id, profile_digest) order after the cursor, the profiles the
routes file provisions for the org that the collection actively approves with a mode the
provision still allows, each with the caller's own account on it. A profile the
collection does not approve, and every other subject's account, stays out. The cursor is
the last key shown; a next page exists exactly when another such profile follows it."""

from urllib.parse import quote
from uuid import UUID

from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import (
    WorkerAccountChoice,
    WorkerAccountsInput,
    WorkerAccountsOutput,
    WorkerProfileCursor,
)
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused, require_worker_member
from server.knowledge.app.mcp_worker_routes import ProfileKey, WorkerProfile, WorkerRoutes
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.domain.mcp_worker_setup import MAX_WORKER_PROFILE_PAGE
from server.knowledge.domain.mcp_worker_source import WorkerMode
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.settings import settings

type _Found = dict[ProfileKey, tuple[WorkerProfile, bool, approvals.MemberApproval]]


async def handle_worker_accounts(input: WorkerAccountsInput) -> WorkerAccountsOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerAccountsOutput(status="denied")
        try:
            subject = await require_worker_member(auth, input.org, input.namespace)
            # Routes run only under the Postgres authority, fixed for the process, so they
            # alone say whether approvals and accounts can be read.
            routes = current_routes()
            if routes is None:
                return WorkerAccountsOutput(status="unavailable")
            found = await _read(input, routes, subject)
            # The reads may outlast a revocation or the source worker runtime stopping:
            # answer only what the caller could still read when they ended.
            if await require_worker_member(auth, input.org, input.namespace) != subject:
                return WorkerAccountsOutput(status="denied")
            if current_routes() is not routes:
                return WorkerAccountsOutput(status="unavailable")
        except WorkerSetupRefused:
            return WorkerAccountsOutput(status="denied")
    return _page(found, input.namespace, limit=input.limit)


async def _read(input: WorkerAccountsInput, routes: WorkerRoutes, subject: str) -> _Found:
    """Up to `limit` + 1 approved profiles after the cursor. The collection's active
    approvals are read a page at a time, and each is kept when the routes file still
    provisions its profile with one of its modes, until one more than a page is found or
    the approvals end."""
    after = (input.after.worker_id, input.after.profile_digest) if input.after else None
    found: _Found = {}
    while True:
        rows = await approvals.member_page(
            input.org, input.namespace, subject, after=after, limit=MAX_WORKER_PROFILE_PAGE
        )
        for key, row in rows.items():
            profile = routes.profile(key[0], input.org, key[1])
            if profile is not None and _modes(profile, row):
                found[key] = (profile, routes.enrolls(key[0]), row)
                if len(found) > input.limit:
                    return found
        if len(rows) < MAX_WORKER_PROFILE_PAGE:
            return found
        after = max(rows)


def _modes(profile: WorkerProfile, approval: approvals.MemberApproval) -> list[WorkerMode]:
    """The approved modes the provision still allows."""
    return [
        mode
        for mode, bit in approvals.MODE_BITS.items()
        if mode in profile.modes and approval.modes & bit
    ]


def _page(found: _Found, namespace: str, *, limit: int) -> WorkerAccountsOutput:
    keys = sorted(found)
    shown = keys[:limit]
    last = shown[-1] if len(keys) > limit else None
    return WorkerAccountsOutput(
        status="ok",
        profiles=[_choice(key, namespace, *found[key]) for key in shown],
        next_page=WorkerProfileCursor(worker_id=last[0], profile_digest=last[1]) if last else None,
    )


def _choice(
    key: tuple[UUID, str],
    namespace: str,
    profile: WorkerProfile,
    enrolls: bool,
    approval: approvals.MemberApproval,
) -> WorkerAccountChoice:
    """The approval within what the provision still allows, as the administrator's list
    shows it, the caller's own account, and where they connect one on a profile a person
    authorizes: the collection's Library, a relative address when the deployment has no
    public address set."""
    modes = _modes(profile, approval)
    account = approval.account
    connect_url = (
        f"{settings.public_base_url.rstrip('/')}/library"
        f"?namespace={quote(namespace, safe='')}&sources=open"
    )
    return WorkerAccountChoice(
        worker_id=key[0],
        profile_digest=key[1],
        approved_modes=modes,
        approved_team_access=bool(modes and approval.team_access and profile.team_access),
        enrollment_configured=enrolls,
        authorization="person" if profile.person_authorization else "operator",
        connect_url=connect_url if profile.person_authorization else None,
        account_linked=account is not None and account.active,
        connection_id=account.connection_id if account is not None else None,
        connection_generation=str(account.generation) if account is not None else "0",
    )
