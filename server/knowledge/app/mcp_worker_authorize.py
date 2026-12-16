"""A person connects their own account on a worker profile from a browser.

A start asks the worker for the authorization address and keeps a pending entry of ids,
a key id, a generation and a digest. A finish hands the code the browser returned to the
worker and links the account the worker stored, for the signed-in caller who started it,
in the collection whose approval allowed it. Loom sees the address and the code, never
the token, the verifier or the client secret; standing is read from each request's own
token, never from the cookie."""

from __future__ import annotations

import asyncio
import logging
import random
import secrets
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, model_validator

from server.auth.jwt import AuthInfo
from server.auth.oauth_store import PENDING_TTL, token_id
from server.core.diagnostics import private_work
from server.core.errors import AuthInsufficientError
from server.core.errors import ValidationError as RequestRefused
from server.core.shielded import drain_waits_for, finish_cleanup, held
from server.knowledge.app import connected_accounts as accounts
from server.knowledge.app.mcp_worker_approval import (
    WorkerSetupRefused,
    require_worker_member,
    write_origin,
)
from server.knowledge.app.mcp_worker_enrollment import (
    AuthorizationBinding,
    EnrollmentRefused,
    issue_authorization_grant,
)
from server.knowledge.app.mcp_worker_enrollment_flow import (
    CHALLENGE_SECONDS,
    EnrollmentAuthority,
    link_worker_account,
)
from server.knowledge.app.mcp_worker_read import WorkerReadRefused
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.mcp_worker_setup_enroll import enrollment_authority
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store import pg_mcp_worker_enrollment as enrollment
from server.observability import audit

log = logging.getLogger(__name__)

_PENDING = "connect-worker:"
# A call that answers `overloaded` (Loom's enrollment slots or the worker's) is made
# again inside these bounds, counted from the request's arrival: a spent entry cannot be
# tried again by the person.
_START_SECONDS = 10.0  # not a setting: bounds the retries of one start
_FINISH_SECONDS = 30.0  # not a setting: bounds the retries of one finish
_RETRY_WAIT_SECONDS = (0.1, 0.3)  # not a setting: the random wait before a retry
# A finish whose connection Loom did not link asks the worker to delete the token it may
# have stored, in a bound of its own.
_CLEANUP_ATTEMPTS = 3  # not a setting: asks of one failed finish
_CLEANUP_WAIT_SECONDS = 0.2  # not a setting: the wait between two of them
# A cleanup asks for this long at most, counted from the failure, whatever ended the
# finish. A call in flight is not cut at the end of the finish's window for retries, so
# the failure can come after it. A stopping server waits 5 seconds for the writes a
# cancelled request left running, the audit row among them, and its cancellation can
# arrive once the cleanup is running.
_CLEANUP_SECONDS = 3.0  # not a setting: inside the shutdown's wait for writes
# How long the cleanup waits for Postgres to revoke Loom's own row, whatever its
# transaction is doing; the rest of the bound is the worker's (`_revoke_row`). The
# removal of a link's row waits as long, after the asking (`_drop_row`).
_ROW_SECONDS = 1.0  # not a setting: a share of the cleanup's bound
# How long the row a finish writes before it sends the code waits for its link. The link
# lands at most about 70 seconds after the row is written: `_FINISH_SECONDS` of
# hand-over retries, one call of a grant's lifetime (`live_grant_seconds`) and one link
# attempt of `CHALLENGE_SECONDS - 1`; the cleanup ends within about 5 more. Past the
# deadline the link is refused and a pass undoes the row
# (`mcp_worker_credentials.undo_expired_links`), so the pass meets no finish that still
# runs.
_LINK_SECONDS = 120  # not a setting: above the longest finish and its cleanup

_Name = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_KeyId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
_Code = Annotated[str, StringConstraints(min_length=1, max_length=2048, pattern=r"^[ -~]+$")]

type FinishStatus = Literal["connected", "declined", "expired", "unavailable"]


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    org: _Name
    namespace: _Name
    worker_id: UUID
    profile_digest: _Digest


class FinishBody(BaseModel):
    """What the browser brought back: the state with the code, or with the error of a
    declined consent."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    state: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    code: _Code | None = None
    error: Annotated[str, StringConstraints(max_length=256)] | None = None

    @model_validator(mode="after")
    def _one_outcome(self) -> Self:
        if (self.code is None) == (self.error is None):
            raise ValueError("exactly one of code and error")
        return self


class _StartAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    authorization_url: Annotated[str, StringConstraints(min_length=1, max_length=8192)]
    key_id: _KeyId


class _FinishAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    status: Literal["ok"]
    generation: Literal[1]


@dataclass(frozen=True, repr=False)
class Started:
    authorization_url: str
    state: str
    # The browser's cookie value; the pending entry holds its digest.
    cookie: str


@dataclass(frozen=True)
class Finished:
    status: FinishStatus
    # Answered only to the subject who started the flow in it.
    namespace: str | None = None
    # Whether this request spent the pending entry, which ends the attempt.
    spent: bool = False


async def _authority(auth: AuthInfo, key: approvals.ApprovalKey) -> EnrollmentAuthority | None:
    """The caller's enrollment authority on a profile a person may authorize. None for a
    caller outside the collection, an unapproved profile and an unprovisioned one alike."""
    try:
        owner = await require_worker_member(auth, key.org, key.namespace)
    except WorkerSetupRefused:
        return None
    authority = await enrollment_authority(key, auth, owner)
    routes = current_routes()
    profile = None if routes is None else routes.profile(key.worker_id, key.org, key.profile_digest)
    if authority is None or profile is None or not profile.person_authorization:
        return None
    return authority


async def admitted[T](call: Callable[[], Awaitable[T]], until: float) -> T:
    """`call`'s answer, asked again after a random wait while it answers `overloaded` and
    the wait ends before `until`. The worker refuses `overloaded` before it writes."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            return await call()
        except (WorkerReadRefused, EnrollmentRefused) as refusal:
            wait = random.uniform(*_RETRY_WAIT_SECONDS)
            if refusal.reason != "overloaded" or loop.time() + wait >= until:
                raise
        await asyncio.sleep(wait)


def _carries_state(address: str, state: str) -> bool:
    """Whether the worker's address is an `https` one of visible ASCII whose `state`
    parameter is the one Loom sent."""
    if not all(33 <= ord(char) <= 126 for char in address):
        return False
    try:
        url = urlsplit(address)
        sent = parse_qs(url.query, keep_blank_values=True).get("state")
    except ValueError:
        return False
    return url.scheme == "https" and bool(url.hostname) and sent == [state]


async def start(auth: AuthInfo, body: StartBody, *, arrived: float) -> Started | None:
    """Start the caller's authorization on the profile, or None, which says nothing of
    why and stores nothing. `arrived` is the loop time the request came in."""
    # The handlers are outside the private scope, which drops every log record.
    try:
        with private_work():
            return await _start(auth, body, arrived)
    except (EnrollmentRefused, WorkerReadRefused, ValidationError):
        return None
    except Exception as e:  # noqa: BLE001 — a store failure answers the one word a refusal does
        log.warning("source worker authorization not started: %s", type(e).__name__)
        return None


async def _start(auth: AuthInfo, body: StartBody, arrived: float) -> Started | None:
    key = approvals.ApprovalKey(body.org, body.namespace, body.worker_id, body.profile_digest)
    authority = await _authority(auth, key)
    if authority is None:
        return None
    route = authority.route
    binding = AuthorizationBinding(
        key.org, authority.owner, key.worker_id, key.profile_digest, uuid4(), uuid4()
    )
    state, cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(32)

    async def ask() -> bytearray:
        grant = issue_authorization_grant(
            binding, "authorize_start", issuer=route.issuer, key=route.grant_key, state=state
        )
        return await route.channel.request_authorization(key.worker_id, "authorize_start", grant)

    answer = _StartAnswer.model_validate_json(await admitted(ask, arrived + _START_SECONDS))
    if not _carries_state(answer.authorization_url, state):
        return None
    # The worker's reply may outlast a revocation.
    if not await authority.is_current(None):
        return None
    await accounts.pending_store.save_pending(
        _PENDING + token_id(state),
        {
            "kind": "worker_account",
            "org": key.org,
            "subject": authority.owner,
            "namespace": key.namespace,
            "worker_id": str(key.worker_id),
            "profile_digest": key.profile_digest,
            "connection_id": str(binding.connection_id),
            "nonce": str(binding.nonce),
            "key_id": answer.key_id,
            "approval_generation": route.approval_generation,
            "binding": token_id(cookie),
        },
        ttl=PENDING_TTL,
    )
    return Started(answer.authorization_url, state, cookie)


def _own_entry(entry: dict[str, Any] | None, org: str, subject: str, cookie: str) -> bool:
    return (
        entry is not None
        and entry.get("kind") == "worker_account"
        and entry.get("org") == org
        and entry.get("subject") == subject
        and bool(cookie)
        and secrets.compare_digest(str(entry.get("binding") or ""), token_id(cookie))
    )


async def finish(
    auth: AuthInfo, state: str, cookie: str, *, code: str | None, arrived: float
) -> Finished:
    """Finish the authorization `state` names for the caller who started it. `code` is
    None for a declined consent. The entry is read, checked and only then spent, so a
    request without the cookie leaves it for its owner; it is spent before the worker is
    asked. The account's row is committed before the worker is sent the code, and the
    link activates it. A connection the worker may hold a token of and Loom did not
    link is revoked at the worker before the answer, or named in a
    `worker_account.orphaned` audit row when the worker did not answer `deleted`, and
    its row is removed; a cancelled finish does the same before its cancellation goes
    on."""
    with private_work():
        try:
            org, subject = await accounts.own_subject(auth)
        except (AuthInsufficientError, RequestRefused):
            return Finished("expired")
        key = _PENDING + token_id(state)
        entry = await accounts.pending_store.pending(key)
        if entry is None or not _own_entry(entry, org, subject, cookie):
            return Finished("expired")
        if await accounts.pending_store.take_pending(key) is None:
            return Finished("expired")  # another request spent it first
        namespace = str(entry["namespace"])
        if code is None:
            return Finished("declined", namespace, spent=True)
        try:
            linked = await _link(auth, entry, subject, code, arrived)
        except Exception:  # noqa: BLE001 — any failure links nothing, and its text may carry the code
            linked = False
        if not linked:
            return Finished("unavailable", namespace, spent=True)
        await audit.emit(
            "worker_account.connected",
            org=org,
            namespace=namespace,
            actor=write_origin(auth).actor,
            subject={
                "worker_id": entry["worker_id"],
                "profile_digest": entry["profile_digest"],
                "connection_id": entry["connection_id"],
            },
        )
        return Finished("connected", namespace, spent=True)


async def _still_current(authority: EnrollmentAuthority, account: enrollment.AccountKey) -> bool:
    """Whether the caller may still connect `account` under the approval the authority
    read (the member, the routes file and the approval, then the erasure ledger) and
    the account's row is committed: written here, inactive with the deadline of its
    link, or the one an earlier attempt of this finish wrote."""
    if not await authority.is_current(None):
        return False
    # The erasure ledger and the approval row, read in one transaction of the account
    # store: the check outside it does not see an erasure that has started. The row is
    # written in it, so an erasure that starts later finds the row.
    async with enrollment.owner_transaction(account) as conn:
        return await authority.is_current(conn) and await enrollment.open_link(
            conn, account, authority.origin, seconds=_LINK_SECONDS
        )


async def _within(write: Coroutine[Any, Any, None], seconds: float, *, name: str) -> None:
    """Run `write` as a task of its own and wait for it `seconds` at most, so the wait
    ends on time: a statement Postgres has not answered by then is cancelled and left to
    roll back and give its connection back, which can take two seconds more."""
    statement = held(write, name=name)
    done, _ = await asyncio.wait({statement}, timeout=max(seconds, 0.0))
    if not done:
        statement.cancel()  # not waited for: its unwinding is not the cleanup's time


async def _revoke_row(
    account: enrollment.AccountKey, until: float, origin: enrollment.WriteOrigin
) -> None:
    """Revoke `account`'s row at generation 1, waiting `_ROW_SECONDS` at most and never
    past the loop time `until`. A link whose commit the finish did not hear (its answer
    lost, the request cancelled or timed out from the COMMIT on) may have left the row
    active; the revocation takes the account's lock, which that transaction holds until
    it ends. Nothing is written when the link did not activate the row. A revocation
    Postgres refused ends the wait at once. The row then stays as it is and the worker
    is asked all the same: no token is kept for the row's sake."""

    async def revoke() -> None:
        try:
            async with enrollment.owner_transaction(account) as conn:
                await enrollment.revoke_account(conn, account, generation=1, origin=origin)
        except Exception:  # noqa: BLE001 — the worker is asked whatever became of the row
            return

    wait = min(until - asyncio.get_running_loop().time(), _ROW_SECONDS)
    await _within(revoke(), wait, name="worker account row revocation")


async def _drop_row(account: enrollment.AccountKey) -> None:
    """Remove the row of `account`'s link, which nothing activated, waiting
    `_ROW_SECONDS` at most, counted from here and not cut at the end of the asking: the
    asking can use its whole bound, and the removal follows it. A row a link activated
    stays. A removal that failed or was not answered in time leaves the row to the pass
    (`mcp_worker_credentials.undo_expired_links`)."""

    async def drop() -> None:
        try:
            async with enrollment.owner_transaction(account) as conn:
                await enrollment.drop_link(conn, account)
        except Exception:  # noqa: BLE001 — the pass removes a row left here
            return

    await _within(drop(), _ROW_SECONDS, name="worker account link row removal")


async def delete_unlinked(
    account: enrollment.AccountKey, until: float, origin: enrollment.WriteOrigin
) -> None:
    """Revoke the account row a link may have committed, then ask the worker to delete
    the token of `account`'s connection, which Loom did not link, until it answers
    `deleted` or the attempts are spent. Loom's row goes first, as in a disconnect, so
    the account is left connected with its token deleted only when Postgres did not let
    the row be revoked (`_revoke_row`). The worker's revocation marks or creates the
    revoked record, so a finish still running there stores nothing that stays. Only
    `deleted` confirms. After any other answer (no routes, a worker or a profile the
    routes do not name, a profile no person authorizes, a record the worker kept, three
    asks unanswered) the token may stay in the worker's mount with no active account row
    to name it: one audit row holds the worker's and the connection's ids, which are not
    secrets, for the operator who deletes the record. Asking stops at the loop time
    `until`; the audit row is written after it too. The row of the link is removed last
    (`_drop_row`), once the worker answered `deleted` or the audit row is written and
    never before either: until then it is the record of where the token is, and the
    pass runs this again for a row left."""
    from server.knowledge.app.mcp_worker_credentials import revoke_at_worker

    await _revoke_row(account, until, origin)
    loop = asyncio.get_running_loop()
    routes = current_routes()
    for attempt in range(_CLEANUP_ATTEMPTS):
        if routes is None:
            break  # nobody to ask
        if attempt:
            await asyncio.sleep(_CLEANUP_WAIT_SECONDS)
        word = await revoke_at_worker(routes, account, 1, until=until)
        if word == "deleted":
            await _drop_row(account)
            return
        # `kept` or `unreached` is answered the same when asked again, and past
        # `until` nobody is asked.
        if word != "pending" or loop.time() >= until:
            break
    recorded = await audit.emit(
        "worker_account.orphaned",
        org=account.org,
        namespace=account.namespace,
        actor=origin.actor,
        subject={
            "worker_id": str(account.worker_id),
            "connection_id": str(account.connection_id),
        },
    )
    if recorded:  # the row's hash: an audit row that was not written keeps the row
        await _drop_row(account)


async def _link(
    auth: AuthInfo, entry: dict[str, Any], subject: str, code: str, arrived: float
) -> bool:
    """Hand the code to the worker and link the account it stored. The caller's
    standing, the approval and the erasure ledger are read before each call that
    carries the code, and the account's row is committed with them (`_still_current`):
    when one changed since the start, or the row is not committed, no such call is
    made, and this returns False or raises. When the link did not follow, the row is
    removed before this raises, and when the worker may have stored a token it is asked
    to delete it first (`_undo`), for `_CLEANUP_SECONDS` at most. A cancellation is such
    a failure: the cleanup runs to its end in a task of its own, and the cancellation
    is raised once it has."""
    key = approvals.ApprovalKey(
        entry["org"], entry["namespace"], UUID(entry["worker_id"]), entry["profile_digest"]
    )
    connection_id = UUID(entry["connection_id"])
    authority = await _authority(auth, key)
    if (
        authority is None
        or authority.owner != subject
        or authority.route.approval_generation != entry["approval_generation"]
    ):
        return False
    account = enrollment.AccountKey(
        key.org, key.namespace, subject, key.worker_id, key.profile_digest, connection_id
    )
    route = authority.route
    binding = AuthorizationBinding(
        key.org, subject, key.worker_id, key.profile_digest, UUID(entry["nonce"]), connection_id
    )
    until = arrived + _FINISH_SECONDS

    stored = False  # whether the worker may hold a token of this connection

    async def hand_over() -> bytearray:
        nonlocal stored
        # A retry may have waited out a revocation or the start of an erasure: the code
        # goes only to a current caller, once the account's row is committed.
        if not await _still_current(authority, account):
            raise EnrollmentRefused()
        grant = issue_authorization_grant(
            binding,
            "authorize_finish",
            issuer=route.issuer,
            key=route.grant_key,
            code=code,
            key_id=entry["key_id"],
        )
        # From the send on the worker may store the token, whatever ends the wait for
        # its answer: a failure, a timeout or this request's cancellation.
        stored = True
        try:
            return await route.channel.request_authorization(
                key.worker_id, "authorize_finish", grant
            )
        except WorkerReadRefused as refusal:
            # A worker that answers `denied` or `overloaded` left no token.
            stored = refusal.reason not in ("denied", "overloaded")
            raise

    async def link() -> None:
        # Each attempt keeps the enrollment's own deadline, which ends before its
        # challenge can expire.
        deadline = asyncio.get_running_loop().time() + CHALLENGE_SECONDS - 1
        await link_worker_account(
            authority, connection_id=connection_id, generation=1, deadline=deadline
        )

    # A cancelled link spends its challenge before the cleanup below starts: a stopping
    # server's drain waits for the block, and so for a cleanup that has yet to start.
    with drain_waits_for("worker account link"):
        try:
            _FinishAnswer.model_validate_json(await admitted(hand_over, until))
            await admitted(link, until)
        except BaseException:  # a cancellation too: a token the worker stored is not left
            await finish_cleanup(
                _undo(account, write_origin(auth), stored=stored), name="worker account cleanup"
            )
            raise
    return True


async def _undo(
    account: enrollment.AccountKey, origin: enrollment.WriteOrigin, *, stored: bool
) -> None:
    """What a finish that did not link leaves behind it. With `stored` the worker may
    hold a token: it is asked to delete it, for `_CLEANUP_SECONDS` from here, and the
    row goes last (`delete_unlinked`). Without it the worker left no token (it answered
    `denied` or `overloaded`, or was sent nothing) and only the row is removed."""
    if stored:
        asking_ends = asyncio.get_running_loop().time() + _CLEANUP_SECONDS
        await delete_unlinked(account, asking_ends, origin)
    else:
        await _drop_row(account)
