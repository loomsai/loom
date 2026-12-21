"""Who an identity provider has deactivated over SCIM 2.0 (`loom.scim_users`).

A SCIM user is an email the provider manages; Loom makes no account for one.
Deactivating revokes outright every subject an SSO sign-in with the email could
reach and refuses that sign-in; reactivating lifts both and leaves the tokens
issued before it dead (docs/operations/sso.md).

SCIM's revocations are its own, under `revocation.SCIM_PREFIX`: it never
writes the row an operator's `loom revoke-token` writes, and a reactivation
lifts only SCIM's. A subject another deactivated user still reaches stays
revoked.

Leases are always taken in this order: the user's, then a userName's it takes
(create, rename), then one per subject the user reaches, in sorted order.

Under the Postgres authority the users are rows of the Postgres table
(`server.auth.pg_scim`, schemas/pg_migrations/104_scim_users.sql), copied from ClickHouse
by the upgrade's one-time boot step (`STEP`); ClickHouse-only keeps the ClickHouse table.

There an org's own SCIM token (`server.auth.org_scim_tokens`) provisions the org's people
too: its users are rows under the org, each id the org's (`user_id`), and every read and
write of a request it makes keeps to them. Its deactivation revokes the subjects the email
reaches in that org alone (`revocation.org_scim_key`) and stops their connections there; the
cell's token keeps its users under org '' and reaches every org. A decision for one org
reads the cell's users and that org's (`any_deactivated`, `scim_people`).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.auth import login, pg_scim, pg_sso_links, revocation, service_accounts
from server.auth.scim_people import refuses_subject as refuses_subject
from server.auth.scim_people import requires_provisioning as requires_provisioning
from server.core import (
    ch_params,
    governance_journal,
    leases,
    mode_steps,
    pg,
    scim_tokens,
    shielded,
)
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.grant_sql import LIVE_GRANT
from server.core.logging_config import log_value
from server.core.pg_registry import equals
from server.core.scim_tokens import tokens as tokens
from server.core.versions import next_version
from server.observability import audit
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims


async def refuses_auth(auth: AuthorizationClaims, *, org: str | None = None) -> bool:
    """Check the effective person and every bearer, creator and parent behind it. Their
    names are names of the token's own org, whichever org is asked, and another org
    decides them by the token's issue time (`refuses_subject`)."""
    from server.auth.gateway import is_end_user
    from server.auth.scim_people import MAX_ITEMS

    if (
        is_end_user(auth)
        and auth.impersonated_by
        and auth.read_scope == "own_user"
        and auth.read_user_id
    ):
        return False
    if len(auth.parent_subjects) >= MAX_ITEMS:
        return True
    extra = (*auth.parent_subjects,)
    if auth.creator:
        extra += (auth.creator,)
    if auth.impersonated_by:
        extra += (auth.impersonated_by,)
    return await refuses_subject(
        auth.subject,
        org=auth.org if org is None else org,
        also=extra,
        home=auth.org,
        issued_at=auth.issued_at,
    )


log = logging.getLogger(__name__)

TABLE = "loom.scim_users"
COLUMNS = (
    "id",
    "user_name",
    "email",
    "emails",
    "addresses",
    "work_addresses",
    "active",
    "deleted",
    "subjects",
    "created_at",
    "updated_at",
    "version",
)
# A PATCH as a function of the row it applies to: the userName and `emails` it leaves.
Patch = Callable[[dict[str, Any]], tuple[str | None, list[dict[str, Any]] | None]]
# The reasons on the revocations a deactivation and a reactivation write.
DEACTIVATED = "scim: deactivated"
REACTIVATED = "scim: reactivated"
_BY = "scim"
# SCIM ids are uuid5 of the email: the same across replicas, retries and a root-secret
# rotation (docs/architecture/security.md says why it is unkeyed). An org's own users take
# uuid5 of the email under a namespace of the org's.
_ID_NAMESPACE = uuid.UUID("6f1c3e0a-5b7d-4c2e-9a41-2d8f0b6e7c13")
_LEASE_TTL_S = 60.0
_LEASE_WAIT_S = 10.0
# not a setting: a statement's ids stay well inside the HTTP request bounds.
_IDS_PER_READ = 1000


class Exists(Exception):
    """A live SCIM user already has this email or userName."""


class Busy(Exception):
    """Another request is changing this user; retry shortly."""


def authorized(presented: str) -> bool:
    """Compare all configured candidates after the cell's token policy admits them."""
    from server.auth.jwt import AuthUnavailable, TokenError
    from server.core import cell

    configured = tokens(settings.scim_token)
    if not configured:
        return False
    named = None
    if settings.cell:
        try:
            named = scim_tokens.token_cell(presented)
        except ValueError:
            raise TokenError("invalid SCIM token", reason="invalid") from None
        if named is not None and named != settings.cell:
            raise TokenError("SCIM token names another cell", reason="invalid")
        problem = scim_tokens.cell_policy_problem(
            settings.scim_token, settings.cell, cell.first_identity()
        )
        if problem is None:
            raise AuthUnavailable("the cell's SCIM identity is not read yet; retry")
        if problem:
            raise AuthUnavailable("the cell's SCIM token configuration is not valid")
    matches = [hmac.compare_digest(presented.encode(), token.encode()) for token in configured]
    matched = any(matches)
    if named is not None and not matched:
        raise TokenError("invalid SCIM token", reason="invalid")
    return matched


def normalized(address: str) -> str:
    return address.strip().lower()


def user_id(email: str, org: str = "") -> str:
    """The SCIM id of `email`: the cell's, or with `org` the org's own."""
    namespace = uuid.uuid5(_ID_NAMESPACE, org) if org else _ID_NAMESPACE
    return str(uuid.uuid5(namespace, normalized(email)))


async def get(uid: str, *, org: str = "") -> dict[str, Any] | None:
    """The SCIM user `uid` of `org` ('' the cell's), unless absent or deleted."""
    row = await _row(uid, org)
    return None if row is None or row["deleted"] else row


async def find(user_name: str, *, org: str = "") -> dict[str, Any] | None:
    """The live SCIM user of `org` ('' the cell's) whose userName is `user_name`, in any
    case (RFC 7643 §4.1.1)."""
    if pg.enabled():
        return await pg_scim.find(user_name.strip(), org=org)
    row = await get_client().query_one(
        f"SELECT * FROM {TABLE} FINAL "
        "WHERE lowerUTF8(user_name) = lowerUTF8({n:String}) AND deleted = 0 LIMIT 1",
        params={"n": user_name.strip()},
    )
    return None if row is None else dict(row)


async def page(
    start: int, count: int, *, email: str | None = None, work: bool = False, org: str = ""
) -> tuple[int, list[dict[str, Any]]]:
    """The total of live SCIM users of `org` ('' the cell's), with `email` among their
    `emails` entries when given (their work entries when `work`), and those from `start`
    (1-based), at most `count`."""
    if pg.enabled():
        address = None if email is None else normalized(email)
        return await pg_scim.page(max(0, start - 1), count, address=address, work=work, org=org)
    ch = get_client()
    where = "deleted = 0"
    params: dict[str, Any] = {"count": count, "skip": max(0, start - 1)}
    if email is not None:
        where += f" AND has({'work_addresses' if work else 'addresses'}, {{a:String}})"
        params["a"] = normalized(email)
    total = await ch.query_one(
        f"SELECT count() AS n FROM {TABLE} FINAL WHERE {where}", params=params
    )
    rows = await ch.query_all(
        f"""
        SELECT * FROM {TABLE} FINAL WHERE {where}
        ORDER BY user_name LIMIT {{count:UInt32}} OFFSET {{skip:UInt32}}
        """,
        params=params,
    )
    return int((total or {}).get("n") or 0), [dict(r) for r in rows]


async def deactivated(email: str, *, org: str) -> bool:
    """One address's `any_deactivated`: the sign-in check."""
    return await any_deactivated([email], org=org)


async def remembered_deactivated(email: str, org: str) -> bool:
    """`deactivated` for `org`, kept as `authz` keeps its person checks, so the checks
    side by side join one read."""
    from server.auth import authz

    scope = revocation.scim_org(org)
    return await authz._remembered(
        ("scim", scope, email), lambda address: deactivated(address, org=scope)
    )


async def any_deactivated(emails: list[str], *, org: str) -> bool:
    """Whether SCIM has deactivated any of `emails` for `org`, deleted users included,
    also once SCIM is turned off: a deactivated email with no account has no revocation,
    only this row, to keep it out. The cell's users decide in every org, and under the
    Postgres authority `org`'s own users decide in it too (`revocation.scim_org`). Reads at
    most `_IDS_PER_READ` emails per statement and stops at the first hit. Raises
    `SignInUnavailable` when it cannot read: a sign-in must not pass unchecked."""
    scope = revocation.scim_org(org)
    ids = sorted({user_id(email) for email in emails})
    own = sorted({user_id(email, scope) for email in emails}) if scope else []
    for start in range(0, len(ids), _IDS_PER_READ):
        part = ids[start : start + _IDS_PER_READ]
        try:
            if pg.enabled():
                found = await pg_scim.any_deactivated(
                    part, scope, own[start : start + _IDS_PER_READ]
                )
            else:
                # A deactivation may have landed a moment ago elsewhere, and the answer
                # refuses a sign-in: a decision statement.
                with own_write_reads(), decision_reads():
                    row = await get_client().query_one(
                        f"SELECT 1 AS x FROM {TABLE} FINAL WHERE id IN {{ids:Array(String)}} "
                        "AND active = 0 LIMIT 1",
                        params={"ids": part},
                    )
                found = row is not None
        except Exception as e:  # a read that failed or ran out of time: retryable
            raise login.SignInUnavailable from e
        if found:
            return True
    return False


async def deleted_subjects(subjects: Sequence[str], *, org: str) -> set[str]:
    """Those of `subjects` a deleted SCIM user's row names: a cell's user, or for `org`
    under the Postgres authority one of the org's own too."""
    named: set[str] = set()
    if pg.enabled():
        wanted = sorted(set(subjects))
        for start in range(0, len(wanted), _IDS_PER_READ):
            part = wanted[start : start + _IDS_PER_READ]
            named |= await pg_scim.deleted_subjects(part, revocation.scim_org(org))
        return named
    with own_write_reads():  # a delete may have landed a moment ago on another replica
        for part in ch_params.chunks(sorted(set(subjects))):
            rows = await get_client().query_all(
                f"SELECT DISTINCT arrayJoin(arrayIntersect(subjects, {{subjects:Array(String)}})) "
                f"AS subject FROM {TABLE} FINAL "
                "WHERE deleted AND hasAny(subjects, {subjects:Array(String)})",
                params={"subjects": part},
            )
            named.update(str(row["subject"]) for row in rows)
    return named


async def create(
    user_name: str, email: str, *, active: bool, emails: list[dict[str, Any]], org: str = ""
) -> dict[str, Any]:
    """Record the SCIM user for `email`, the cell's or with `org` the org's own. Raises
    Exists when one is live, once a retried re-create has waited out its cutoff. A deleted
    one comes back, still deactivated unless `active`. `emails` is the provider's list the
    email was keyed from."""
    uid = user_id(email, org)
    cleanup_row: dict[str, Any] | None = None
    try:
        async with _held(_user_lease(uid)), _held(_name_lease(user_name, org)):
            row = await _row(uid, org)
            exists = row is not None and not row["deleted"]
            if row is None:
                row = {
                    "org": org,
                    "id": uid,
                    "email": normalized(email),
                    "emails": "[]",
                    "active": 1,
                    "deleted": 0,
                    "subjects": [],
                    "created_at": datetime.now(UTC),
                }
            cutoff = None
            previous_subjects = list(row["subjects"])
            if exists:
                # A provider retrying a create that failed or timed out finishes it,
                # waits out what is left of its cutoff, then gets its 409.
                if bool(row["active"]) == active:
                    cleanup_row = row if not active else None
                    row, cutoff = await _set_active(row, active)
            else:
                await _refuse_taken(user_name, uid, org)
                _note_another_name(uid, user_name, email)
                changes = {
                    "user_name": user_name.strip(),
                    "deleted": 0,
                    "emails": json.dumps(emails),
                }
                cleanup_row = row if not active else None
                row, cutoff = await _set_active(row, active, **changes)
    except BaseException:  # A failed or cancelled deactivation still fences its connections.
        if cleanup_row is not None:
            await _repair_failed_connections(cleanup_row, erase_owner=False)
        raise
    if not row["active"]:  # a retry too: it finishes what a failed try left
        await _revoke_tokens(row, previous_subjects=previous_subjects)
    await _wait_out(cutoff)
    if exists:
        raise Exists
    return row


async def update(
    uid: str,
    *,
    active: bool | None = None,
    user_name: str | None = None,
    emails: list[dict[str, Any]] | None = None,
    patched: Patch | None = None,
    org: str = "",
) -> dict[str, Any] | None:
    """Set `active`, rename the userName (it is not the key) and/or replace the provider's
    `emails` list of `org`'s user `uid` ('' the cell's); None when there is no such user.
    `patched` computes the userName and list from the row read under the user's lease, so
    two PATCHes at once each apply to what the other left."""
    cleanup_row: dict[str, Any] | None = None
    try:
        async with _held(_user_lease(uid)):
            row = await get(uid, org=org)
            if row is None:
                return None
            previous_subjects = list(row["subjects"])
            if patched is not None:
                user_name, emails = patched(row)
            changes = {} if emails is None else {"emails": json.dumps(emails)}
            if not user_name or user_name.strip() == row["user_name"]:
                cleanup_row = (
                    row if active is False or (active is None and not row["active"]) else None
                )
                new, cutoff = await _set_active(row, active, **changes)
            else:
                async with _held(_name_lease(user_name, org)):
                    await _refuse_taken(user_name, uid, org)
                    renamed = user_name.strip()  # kept as sent, matched in any case
                    _note_another_name(uid, renamed, row["email"])
                    cleanup_row = (
                        row if active is False or (active is None and not row["active"]) else None
                    )
                    new, cutoff = await _set_active(row, active, user_name=renamed, **changes)
    except BaseException:  # A failed or cancelled deactivation still fences its connections.
        if cleanup_row is not None:
            await _repair_failed_connections(cleanup_row, erase_owner=False)
        raise
    if not new["active"]:  # a retry too: it finishes what a failed try left
        await _revoke_tokens(new, previous_subjects=previous_subjects)
    await _wait_out(cutoff)
    return new


def _note_another_name(uid: str, user_name: str, email: str) -> None:
    if normalized(user_name) != normalized(email):
        # Deactivations follow the email: say so where an operator will look.
        log.warning(
            "scim: user %s has a userName other than its email; Loom keys on the email",
            log_value(uid),
        )


def emails_of(row: dict[str, Any]) -> list[dict[str, Any]]:
    """The provider's `emails` list as last written: value, type, primary."""
    return list(json.loads(row["emails"]))


def is_primary(value: Any) -> bool:
    """A SCIM `primary` flag as providers send it (true, "True")."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True or value == 1


async def delete(uid: str, *, org: str = "") -> bool:
    """A SCIM DELETE of `org`'s user `uid` ('' the cell's): the user is deactivated and
    answers 404 from now on. A retry of one whose token step failed finishes it, and still
    answers 404."""
    cleanup_row: dict[str, Any] | None = None
    try:
        async with _held(_user_lease(uid)):
            row = await _row(uid, org)
            if row is None:
                return False
            previous_subjects = list(row["subjects"])
            deleted = bool(row["deleted"])
            # A retry finishes a failed try. The addresses beside the email keep no one out.
            cleanup_row = row
            row, _ = await _set_active(row, False, deleted=1, emails="[]")
    except BaseException:  # A failed or cancelled deactivation still fences its connections.
        if cleanup_row is not None:
            await _repair_failed_connections(cleanup_row, erase_owner=True)
        raise
    await _revoke_tokens(row, previous_subjects=previous_subjects)
    return not deleted


async def _refuse_taken(user_name: str, uid: str, org: str) -> None:
    """Raise Exists when another live user of `org` holds `user_name`: a filter must
    find one. Run under the userName's lease, so two creates cannot both pass."""
    with own_write_reads():
        other = await find(user_name, org=org)
    if other is not None and other["id"] != uid:
        raise Exists


def _user_lease(uid: str) -> str:
    return f"scim-user:{uid}"


def _name_lease(user_name: str, org: str = "") -> str:
    # Hashed like the id: the lease store is no place for an address.
    return f"scim-username:{user_id(user_name, org)}"


def _subject_lease(subject: str) -> str:
    # Hashed, but not keyed as the audit's: the CLI may not hold the root secret.
    return f"scim-subject:{uuid.uuid5(_ID_NAMESPACE, subject)}"


@asynccontextmanager
async def _held(name: str) -> AsyncIterator[None]:
    try:
        async with leases.holding(name, ttl_s=_LEASE_TTL_S, wait_s=_LEASE_WAIT_S) as held:
            if not held:
                raise Busy
            yield
    except leases.LeaseUnavailable as e:  # the store did not answer, or the work ran long
        raise Busy from e


@asynccontextmanager
async def subject_leases(subjects: list[str]) -> AsyncIterator[None]:
    """One lease per subject, in sorted order, so users sharing one never
    interleave their revocations and two never wait on each other in a cycle.
    An operator's `loom revoke-token --scim` takes it too: it never lands
    between a reactivation's read of a revocation and its lift."""
    async with AsyncExitStack() as held:
        for subject in sorted(set(subjects)):
            await held.enter_async_context(_held(_subject_lease(subject)))
        yield


async def _row(uid: str, org: str = "") -> dict[str, Any] | None:
    """The row of `org`'s user `uid` ('' the cell's), deleted or not, with its `org`."""
    if pg.enabled():
        return await pg_scim.get(uid, org=org)
    with own_write_reads():
        row = await get_client().query_one(
            f"SELECT * FROM {TABLE} FINAL WHERE id = {{id:String}}", params={"id": uid}
        )
    return None if row is None else dict(row)


def _org(row: dict[str, Any]) -> str:
    """The org whose own user `row` is; '' for the cell's, as every ClickHouse row is."""
    return str(row.get("org") or "")


async def _revoke_tokens(row: dict[str, Any], *, previous_subjects: Sequence[str] = ()) -> None:
    # Past the leases, as it may claim many token names. It lists revoked the
    # tokens the revocations kill and frees their names; one made after a
    # reactivation's or an operator's cutoff stays live.
    from server.auth.account_lifecycle import stop_connections

    # An org's own user's connections and service accounts are stopped in that org alone,
    # the connections whatever their age, as no token of the subject's there is live.
    org = _org(row)
    try:
        await stop_connections(
            sorted(set(row["subjects"]) | set(previous_subjects)),
            erase_owner=bool(row["deleted"]),
            respect_cutoff=not org,
            org=org or None,
        )
    finally:
        # Service accounts are revoked even when the connection stop or an owner's
        # erasure fails.
        await service_accounts.revoke_created_by(row["subjects"], revoked_by=_BY, org=org)


async def _repair_failed_connections(row: dict[str, Any], *, erase_owner: bool) -> None:
    """Outside SCIM leases, finish local cleanup without provider work on an error tail."""
    from server.auth.account_lifecycle import stop_connections

    async def repair() -> None:
        org = _org(row)
        async with asyncio.timeout(settings.knowledge_connected_stop_timeout_s):
            subjects = sorted(set(row["subjects"]) | set(await _subjects(row["email"], org)))
        # stop_subjects bounds the stop and the owner erasure in a window each; an outer
        # bound here could spend the erasure's time on the stop.
        if org:
            await stop_connections(subjects, revoke=False, erase_owner=erase_owner, org=org)
        else:
            await stop_connections(
                subjects, revoke=False, erase_owner=erase_owner, respect_cutoff=True
            )

    try:
        await shielded.to_its_end(repair(), name="SCIM connection cleanup")
    except Exception:  # noqa: BLE001 — preserve the failed request; no cleanup success is reported
        pass


async def _wait_out(cutoff: datetime | None) -> None:
    # Past the leases, so a deactivation sent meanwhile does not wait on it and
    # turn Busy; until every replica is past it, a token issued before stays revoked.
    if cutoff is not None:
        await revocation.wait_out(cutoff)


async def _set_active(
    row: dict[str, Any], active: bool | None, **changes: Any
) -> tuple[dict[str, Any], datetime | None]:
    """The row as written, and the cutoff of what it lifted for the caller to
    wait out once it lets its leases go (one long past costs nothing). `active`
    None keeps the user as they are: an active one converges, an inactive one
    repeats its deactivation."""
    if active or (active is None and row["active"]):
        return await _converge_active(row, bool(active), **changes)
    return await _deactivate(row, **changes), None


async def _deactivate(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
    org = _org(row)
    while True:
        new = {**row, **changes, "active": 0}
        found = await _subjects(row["email"], org)
        known = set(row["subjects"])
        async with subject_leases([*known, *found]):
            # Going inactive revokes, and records, what the email reaches now: an
            # account an operator has since moved to another email is that person's.
            if row["active"]:
                new["subjects"] = subjects = sorted(found)
            else:
                # A repeat also re-revokes what a reactivation let go while out of
                # reach; an operator's give-back of a subject this user knew stays.
                new["subjects"] = sorted(known | set(found))
                rows = await revocation.scim_revocations(sorted(found), org=org)
                given_back = {s for s in known if s in rows and rows[s]["revoked_by"] != _BY}
                subjects = sorted(set(found) - _outright(rows) - given_back)
            for subject in subjects:
                await revocation.scim_revoke(
                    subject, reason=DEACTIVATED, revoked_by=_BY, reread=False, org=org
                )
                if not org:  # an org's own revocation reaches nothing beyond the org
                    await _flag_collateral(new["id"], subject, found.get(subject, set()))
            await _write_audited(row, new)
        # The snapshot re-read each revocation would make, once and past the leases.
        await revocation.refresh()
        if not set(await _subjects(row["email"], org)) - set(new["subjects"]):
            return new
        # An account made before the row said inactive (a first sign-in's JIT):
        # revoke it too, with the sessions and tokens it made meanwhile.
        row, changes = new, {}


async def _converge_active(
    row: dict[str, Any], reactivating: bool, **changes: Any
) -> tuple[dict[str, Any], datetime | None]:
    """The only way a user ends active: write the row, then lift what SCIM still
    revokes outright of every subject the email reaches, whatever a failed
    request left. The cutoff is for the caller to wait out: what this call
    lifted, and for a reactivation (or its retry) the newest SCIM narrowed to."""
    org = _org(row)
    new = {**row, **changes, "active": 1}
    subjects = sorted(set(row["subjects"]) | set(await _subjects(row["email"], org)))
    rows = await revocation.scim_revocations(subjects, org=org)
    if not _outright(rows):  # nothing to lift, as on most pushes: no subject lease
        await _write_audited(row, new)
        return new, _newest_cutoff(rows) if reactivating else None
    async with subject_leases(subjects):
        # Taken before the row: a token a sign-in gets once the row says active
        # is past it from the next second on. And past every token issued before
        # the revocations it lifts, by a replica whose clock runs ahead.
        lift_to = max(
            datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1),
            *(
                revocation.past_every_token_before(as_aware_utc(r["revoked_at"]))
                for r in rows.values()
                if r["issued_before"] is None
            ),
        )
        # The row first: a lift that fails leaves the user active and still
        # revoked, never inactive with a subject let go. A retry lifts the rest.
        await _write_audited(row, new)
        lifted = await _lift(row, subjects, lift_to)
    await revocation.refresh()
    if lifted:
        return new, lift_to
    return new, _newest_cutoff(rows) if reactivating else None


async def _write_audited(row: dict[str, Any], new: dict[str, Any]) -> None:
    """Write the row, then audit its transition. A write that raised may have
    landed and lost its reply, and a retry would find the row changed and
    audit nothing: so the row is read back, and what landed is audited."""
    from server.auth.authz import forget_ended

    forget_ended("scim", row["email"])
    try:
        if new != row or "updated_at" not in row:  # a change, or a user not yet written
            await _write(new)
    except Exception:  # re-raised: what landed is audited before the error goes on
        try:
            landed = await _row(row["id"], _org(row))
        except Exception:  # noqa: BLE001 — the write's own error is the one to raise
            landed = None
        if landed is not None:
            await _audit_transition(row, landed)
        raise
    finally:  # this process's acted-for check reads the row afresh
        forget_ended("scim", row["email"])  # new["email"] is the same: the id derives from it
    await _audit_transition(row, new)


async def _audit_transition(row: dict[str, Any], new: dict[str, Any]) -> None:
    if bool(new["active"]) != bool(row["active"]):
        await _audit("auth.scim_reactivated" if new["active"] else "auth.scim_deactivated", new)
    if new["deleted"] and not row["deleted"]:
        await _audit("auth.scim_deleted", new)


async def _subjects(email: str, org: str = "") -> dict[str, set[str]]:
    """Every subject an SSO sign-in with `email` could reach, in any org (in `org` alone
    for an org's own user), and the orgs it is reached in. Unlike sign-in, several are no
    reason to stop: each is revoked. Under Postgres from the registry's and the links'
    heads."""
    if pg.enabled():
        reached = await pg_sso_links.reaching(email, pg_sso_links.Reach(org=org))
        rows = [r for r in reached if r["owner_email"]]
    else:
        with own_write_reads():
            rows = await get_client().query_all(
                """
                SELECT DISTINCT owner_email, org FROM loom.namespaces FINAL
                WHERE contact_email = {email:String} AND active = 1 AND owner_email != ''
                  AND (password_hash = '' OR (org, namespace) IN (
                      SELECT org, namespace FROM loom.sso_links FINAL
                      WHERE email = {email:String} AND linked = 1
                  ))
                """,
                params={"email": email},
            )
    found: dict[str, set[str]] = {}
    for r in rows:
        found.setdefault(r["owner_email"], set()).add(r["org"])
    return found


async def _flag_collateral(uid: str, subject: str, orgs: set[str]) -> None:
    """Log and audit `subject`, just revoked, when it also holds accounts or
    grants beyond `orgs`, the orgs where the email reaches that subject: a
    subject is a name, not an org's, and the same one may be someone else's
    elsewhere."""
    elsewhere = await _orgs_beyond(subject, orgs)
    if not elsewhere:
        return
    # Failing closed, it stays revoked; an operator sees it and can give it back.
    log.warning(
        "scim: deactivating %s revokes a subject that also holds accounts or grants "
        "in %s, which this email does not reach (see `loom revoke-token --list`)",
        uid,
        ", ".join(elsewhere),
    )
    await audit.emit(
        "auth.scim_collateral",
        org="-",
        namespace="-",
        actor=_BY,
        subject={"id": uid, "subject": _keyed(subject), "orgs": elsewhere},
    )


async def _orgs_beyond(subject: str, orgs: set[str]) -> list[str]:
    """The orgs other than `orgs` where `subject` owns an account or holds a grant."""
    if pg.enabled():
        if pg.unstorable(subject):
            return []
        rows = await pg.fetch(_PG_ORGS_BEYOND, subject, sorted(orgs))
        return [str(r["org"]) for r in rows]
    rows = await get_client().query_all(
        f"""
        SELECT DISTINCT org FROM (
            SELECT org FROM loom.namespaces FINAL WHERE owner_email = {{s:String}} AND active = 1
            UNION ALL
            SELECT org FROM loom.namespace_grants FINAL
            WHERE lower(subject) = lower({{s:String}}) AND {LIVE_GRANT}
        )
        WHERE org NOT IN {{orgs:Array(String)}}
        ORDER BY org
        """,
        params={"s": subject, "orgs": sorted(orgs)},
    )
    return [r["org"] for r in rows]


# `_orgs_beyond` on the Postgres heads, on `namespaces_owner_active` and
# `namespace_grants_by_subject`.
_PG_ORGS_BEYOND = f"""
SELECT DISTINCT org FROM (
    SELECT org FROM loom.namespaces WHERE {equals("owner_email", "$1")} AND active
    UNION ALL
    SELECT org FROM loom.namespace_grants
    WHERE lower(subject) = lower($1::text COLLATE "C") AND {LIVE_GRANT}
) AS held
WHERE NOT (org = ANY($2::text[]))
ORDER BY org
"""


async def _lift(row: dict[str, Any], subjects: list[str], cutoff: datetime) -> bool:
    """Narrow SCIM's outright revocations of `subjects` to the tokens issued
    before `cutoff`; whether it narrowed any. A subject another deactivated (or
    deleted) user also reaches stays revoked: lifting it would let that one back in."""
    org = _org(row)
    rows = await revocation.scim_revocations(subjects, org=org)  # again, under the leases
    lifted = False
    for subject in sorted(_outright(rows)):
        if await _held_by_another_inactive(row["id"], subject, org):
            if not row["active"]:  # said as the user comes back, not on every push
                log.warning(
                    "scim: reactivating %s leaves a subject revoked that another "
                    "deactivated user still reaches",
                    row["id"],
                )
            continue
        await revocation.scim_revoke(
            subject,
            issued_before=cutoff,
            reason=REACTIVATED,
            revoked_by=_BY,
            reread=False,
            org=org,
        )
        lifted = True
    return lifted


def _outright(rows: dict[str, dict[str, Any]]) -> set[str]:
    """The subjects SCIM revokes outright (an operator's `--scim` row always narrows)."""
    return {s for s, r in rows.items() if r["issued_before"] is None}


def _newest_cutoff(rows: dict[str, dict[str, Any]]) -> datetime | None:
    """The newest cutoff a reactivation narrowed SCIM's revocations to; an
    operator's (`--scim`) is never waited out."""
    cutoffs: list[datetime] = [
        r["issued_before"] for r in rows.values() if r["issued_before"] and r["revoked_by"] == _BY
    ]
    if not cutoffs:
        return None
    return as_aware_utc(max(cutoffs))


async def _held_by_another_inactive(uid: str, subject: str, org: str = "") -> bool:
    """Whether another deactivated (or deleted) user's email reaches `subject`
    now, by `_subjects`' rules; for an org's own user, another of the org's that reaches
    it in the org. Under Postgres one statement on the heads."""
    if pg.enabled():
        return await pg_scim.inactive_reaching(uid, subject, org=org)
    with own_write_reads():
        row = await get_client().query_one(
            f"""
            SELECT 1 AS x FROM {TABLE} FINAL
            WHERE active = 0 AND id != {{id:String}} AND email IN (
                SELECT contact_email FROM loom.namespaces FINAL
                WHERE owner_email = {{s:String}} AND active = 1
                  AND (password_hash = '' OR (org, namespace, contact_email) IN (
                      SELECT org, namespace, email FROM loom.sso_links FINAL
                      WHERE linked = 1
                  ))
            )
            LIMIT 1
            """,
            params={"id": uid, "s": subject},
        )
    return row is not None


async def _write(row: dict[str, Any]) -> None:
    entries = [e for e in emails_of(row) if normalized(e["value"])]
    row.update(
        addresses=[normalized(e["value"]) for e in entries],
        work_addresses=[normalized(e["value"]) for e in entries if normalized(e["type"]) == "work"],
    )

    async def write() -> None:
        if pg.enabled():
            row["created_at"], row["updated_at"] = await pg_scim.upsert(row)
            return
        ch = get_client()
        version = await next_version(ch, TABLE, {"id": row["id"]})
        row.update(updated_at=datetime.now(UTC), version=version)
        await ch.insert(TABLE, [{c: row[c] for c in COLUMNS}])

    # Postgres keys a user by its org too: an org's own user is compared with its stored
    # row in that org, and its records are filed under the org.
    org = _org(row)
    rows = [{c: row[c] for c in COLUMNS if c in row} | {"org": org}]
    await governance_journal.governed_write(
        TABLE, rows, write, stored=lambda: governance_journal.one_row(_row(row["id"], org))
    )


def _keyed(subject: str) -> str:
    """A hash of `subject` keyed with the root secret: a list of addresses
    does not reverse it, as it would an unkeyed one."""
    key = hmac.new(settings.jwt_secret.encode(), b"scim-audit", hashlib.sha256).digest()
    return hmac.new(key, subject.encode(), hashlib.sha256).hexdigest()


async def _audit(event: str, row: dict[str, Any]) -> None:
    # No address or subject in clear: the SCIM id (a pseudonym the provider
    # holds with the email) and keyed hashes of the subjects.
    await audit.emit(
        event,
        org=_org(row) or "-",
        namespace="-",
        actor=_BY,
        subject={"id": row["id"], "subjects": [_keyed(s) for s in row["subjects"]]},
    )


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------

STEP = "table_copied:scim_users"
_COPY_PAGE = 5000  # not a setting: one read and one transaction of a step run once


def copy_step(ch: Any) -> mode_steps.Step:
    """The one-time step that copies every SCIM user from ClickHouse into Postgres, a page
    of ids at a time from the last id copied. No erasure reaches a SCIM user, which holds no
    memory content, so it leaves no saga's scope out. It clears nothing: no build reads
    ClickHouse's rows under the Postgres authority."""

    async def page(after: str | None) -> mode_steps.Page:
        rows = await _copy_page(ch, after, _COPY_PAGE)
        if not rows:
            return mode_steps.Page(None, None)
        last = rows[-1]["id"] if len(rows) == _COPY_PAGE else None
        return mode_steps.Page(lambda conn: pg_scim.copy_rows(conn, rows), last)

    return mode_steps.Step(page)


async def _copy_page(ch: Any, after: str | None, limit: int) -> list[dict[str, Any]]:
    """The next `limit` users after the id `after`, in id order: every row, deactivated and
    deleted ones too, since none lapses. An id is `user_id`'s uuid, so it is a cursor."""
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT * FROM {TABLE} FINAL WHERE id > {{after:String}} "
        "ORDER BY id LIMIT {limit:UInt32}",
        params={"after": after or "", "limit": limit},
    )
    return rows


async def require_copied() -> None:
    """Under the Postgres authority, raise mode_steps.StepOpen until the upgrade's copy of
    the SCIM users has passed: a command reading them before would find no deactivated
    person's row. Nothing under ClickHouse-only."""
    if pg.enabled():
        await mode_steps.require_passed(STEP)
