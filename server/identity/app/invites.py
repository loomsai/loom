"""grants.{invite,list_invites,cancel_invite,accept_invite} handlers, and the email a
namespace.join request sends its admins (`tell_admins`).

`grants.invite` gives a person a role by what an admin knows of them. A handle that owns
an active namespace of the org (an account's own, or one registered for that owner) or
holds a live grant there, or an email verified for an account, is granted at once.
An email no account holds gets an invitation link, of which Loom keeps only the
secret's hash. The server emails only an address an account of the org signs in with,
whatever its domain: the link to a password account's, and a notice to a person granted
by a verified email. The link gives its role once, to whoever opens it, under
the account they sign in with. A password account's email is never verified, so this is
how a person is reached by email on a server without single sign-on. Where sign-in is
single sign-on only (`oauth_login_provider = "oidc"`), every account's email is verified
by the identity provider, so the email is granted as typed and reaches that person at
their first sign-in, with no link to pass on. Any other handle is refused, so a typo is
never kept as a grant for whoever signs up under it later. A request with no token, which
only auth off serves, grants such a handle or email as typed.

An invitation stands on its maker as a delegated token stands on its creator
(`_maker_stands`): grants that make them admin there, read as the gate reads them, an
active account and no revocation of their subject or of tokens as old as the link,
checked when the link is made and again when it is accepted. An admin only a token's
claim makes cannot make one.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import idna

from server.auth import org_connections
from server.auth.attempts import Attempts
from server.auth.authz import subject_grant_role
from server.auth.delegation import creator_account_active
from server.auth.fail_closed import reset, unreadable
from server.auth.grant_claims import invite_change
from server.auth.revocation import is_revoked
from server.auth.self_signup import valid_signup_email
from server.auth.sharing import is_collection
from server.core.ch import own_write_reads
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.errors import (
    BackendUnavailableError,
    GrantWouldDowngradeError,
    NotFoundError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.principals import (
    USER,
    end_user_revocation_subject,
    has_aliases,
    is_reserved_subject,
    principal_id,
)
from server.core.shielded import finish_cleanup
from server.identity.api.models_grants import (
    GrantsAcceptInviteInput,
    GrantsAcceptInviteOutput,
    GrantsCancelInviteInput,
    GrantsCancelInviteOutput,
    GrantsCreateInput,
    GrantsInviteInput,
    GrantsInviteOutput,
    GrantsListInvitesInput,
    GrantsListInvitesOutput,
    _InviteEntry,
)
from server.identity.app import mail
from server.identity.app.grants import enforce_principal_target, store_grant
from server.identity.domain import invites as domain
from server.identity.domain.grants import GrantState
from server.identity.domain.join_policy import CODE_KIND, code_role_ceiling_violation, role_word
from server.identity.store import grants as grants_repo
from server.identity.store import invites as invites_repo
from server.identity.store import namespaces as namespaces_repo
from server.observability.budget_shape import note_budget_shape
from server.operations.base import GRANT_ROLES, GrantRoleStr, Role, grant_rank
from server.settings import settings

log = logging.getLogger(__name__)

# Invitation, notice and join-request emails, so that the server's mail is no relay for a
# namespace admin or a requester (whom any sign-up can make): per org, which more sign-ups
# do not multiply, per sender, and per mailbox. Past any of them the invitation is still
# made, and its link is the inviter's to pass on; a grant is made without its notice, and
# a request waits in the dashboard.
_mail_by_org = Attempts("invite.mail.org", 100, 3600)
# Each row stores its kind, so builds N-1 and N must name this one alike to count one
# sender together.
_mail_by_sender = Attempts("invite.mail.inviter", 20, 3600)
_mail_by_address = Attempts("invite.mail.address", 3, 86400)
# The most mailboxes one join request asks: one send per mail thread, so none queues
# behind another of the request, and a bounded share of the org's hourly mail.
_MAILBOXES_ASKED = mail.THREADS
_GONE = (
    "this invitation link admits nobody now: it is used, cancelled or expired, its "
    "namespace is deleted, or its maker no longer stands behind it; ask for a new one"
)


def _role(value: str) -> GrantRoleStr | None:
    """A role read back from a row; None for one this build does not know."""
    return next((r for r in GRANT_ROLES if r == value), None)


def mail_maker() -> str:
    """Whose admin an invitation stands on, and whom any email is counted against: a
    delegated token's creator, else the caller."""
    from server.auth.context import current_auth

    auth = current_auth()
    return str(auth.creator or auth.subject) if auth is not None else ""


def _shown_name(subject: str) -> str:
    """`subject` as an email names them: a person's handle, else "" for a service account
    acting as itself or an end user's `user:<id>`, who name nobody the reader knows. An
    invitation or notice passes `mail_maker()`, so a delegated token's creator, or the
    subject an on-behalf request acts for, is named; a join request passes its requester,
    the token's own subject, so a request through a service account's delegated token
    names nobody."""
    from server.auth.context import current_auth

    auth = current_auth()
    as_itself = (
        auth is not None and auth.is_service_account and not (auth.creator or auth.impersonated_by)
    )
    return subject if has_aliases(subject) and not as_itself else ""


def _person(to: str) -> str:
    """`to` as a person's spelling, or a refusal that names the op for the others."""
    person = to.strip()
    if not has_aliases(person.lower()) or is_reserved_subject(person):
        raise ValidationError(
            "invite a person by login handle or email; grants.create grants a service account "
            "or an end user's user:<id>, and on a collection a group, an agent or everyone"
        )
    return person


async def _held(org: str, person: str) -> str | None:
    """The subject an account signs in as for `person`, as stored; None when there is
    none. An email counts only through the account it is verified for: a row's
    `owner_email` and a grant's subject are whatever their writer typed. A handle counts
    when an active row is owned under it or a live grant in the org is stored under it
    (a person whose tokens Loom did not mint at sign-in has no account row): sign-up
    refuses such a name (`self_signup.refuse_empowered`), so no later account takes
    a grant meant for it."""
    from server.auth.aliases import verified_owner

    if "@" in person:
        return await verified_owner(org, person)
    handle = await namespaces_repo.account_handle(org, person)
    return handle or await grants_repo.granted_spelling(org, person)


async def handle_grants_invite(input: GrantsInviteInput) -> GrantsInviteOutput:
    person = _person(input.to)
    enforce_principal_target(input.namespace, person)
    subject = await _held(input.org, person)
    if subject is not None:
        # An email verified for an account is someone in the org, told where the role is.
        return await _granted(input, subject, notify=person if "@" in person else "")
    maker = mail_maker()
    if not maker:
        # A request with no token, which only auth off serves: no one signs in to accept.
        return await _granted(input, person)
    if "@" not in person:
        raise NotFoundError(
            f"no account in {quoted_name(input.org)} signs in as {person!r}: check the login "
            "handle, or invite them by email"
        )
    if not valid_signup_email(person.lower()):
        # One plain address, so it names one recipient and keys its own mail limit.
        raise ValidationError(f"{person!r} is not an email address")
    # Where people sign in through an identity provider (the deployment's or the org's
    # own), the grant waits for their first sign-in: no password invite is sent.
    if await org_connections.sso_only(input.org):
        return await _granted(input, person)
    kind = await namespaces_repo.active_kind(input.org, input.namespace)
    if kind is None:
        raise NotFoundError(
            f"{input.org}/{input.namespace} is not an active namespace: register or restore it "
            "before inviting anyone"
        )
    ceiling = code_role_ceiling_violation(kind, input.role)
    if ceiling:
        raise ValidationError(ceiling, code="ROLE_CEILING")
    return await _invite(input, person.lower(), maker, kind)


async def _granted(
    input: GrantsInviteInput, subject: str, *, notify: str = ""
) -> GrantsInviteOutput:
    """Grant `subject`, and email `notify`, an address of someone in the org, where the
    role is, as the server sends mail and the mail limits allow; a request with no token
    has no inviter to count them against, and emails nobody."""
    # The answer names the subject the row is stored under: an email-shaped handle another
    # account verified moves onto that account's handle.
    _, stored = await store_grant(
        GrantsCreateInput(
            org=input.org, namespace=input.namespace, subject=subject, role=input.role
        )
    )
    maker = mail_maker()
    emailed = bool(notify and maker) and await _notify(input, maker, notify.lower())
    return GrantsInviteOutput(outcome="granted", role=input.role, subject=stored, emailed=emailed)


async def _notify(input: GrantsInviteInput, maker: str, to: str) -> bool:
    if not mail.can_send():
        return False
    try:
        # Read before a mail limit counts this email, so a failed read spends none.
        kind = await namespaces_repo.active_kind(input.org, input.namespace)
        if not await _may_mail(input.org, maker, to):
            return False
        return await mail.send_notice(
            to,
            inviter=_shown_name(maker),
            namespace=input.namespace,
            role=role_word(kind, input.role),
            url=mail.link_base() + _opens(input.namespace, kind),
        )
    except Exception as e:  # noqa: BLE001 — the grant is written; its notice must not fail it
        log.warning("invite notice: not sent: %s", type(e).__name__)
        return False


async def tell_admins(
    org: str, namespace: str, *, kind: str, requester: str, role: str, admins: list[str]
) -> None:
    """Tell up to `_MAILBOXES_ASKED` mailboxes of `admins`, the first in address order,
    that `requester` asks for `role` on `namespace`, as the server sends mail and the mail
    limits allow. The limits count the person behind the request (`mail_maker`), so tokens
    they delegate do not multiply theirs, and a request with no token has nobody to count
    them against, so it emails nobody. The request is on file, so nothing here fails the
    join."""
    maker = mail_maker()
    if not admins or not maker or not mail.can_send():
        return
    url = mail.link_base() + _opens(namespace, kind)
    name, word = _shown_name(requester), role_word(kind, role)
    admitted = await admins_to_mail(org, maker, admins, what="join request mail")
    # Side by side, a thread each: the join waits for the slowest send, not for each in turn.
    # A failed send is logged in `_deliver`.
    await asyncio.gather(
        *(
            mail.send_request(to, requester=name, namespace=namespace, role=word, url=url)
            for to in admitted
        )
    )


async def admins_to_mail(org: str, maker: str, admins: list[str], *, what: str) -> list[str]:
    """The login emails of `admins` that may be mailed, the first `_MAILBOXES_ASKED`
    mailboxes in address order, each admitted by the mail limits counted against `maker`.
    A failed read or limit admits nobody more and is logged under `what`: what the email
    tells is on file, so nothing here raises."""
    try:
        emails = await namespaces_repo.login_emails(org, admins)
    except Exception as e:  # noqa: BLE001 — what the email tells is on file; it must not fail
        log.warning("%s: not sent: %s", what, type(e).__name__)
        return []
    admitted: list[str] = []
    seen: set[str] = set()
    # One email per mailbox, as the limits spell it, and one address at a time, so the room
    # left under a limit goes to the first addresses: attempts made side by side near a limit
    # can all be refused at its recount, and still count.
    for to in emails:
        if len(seen) == _MAILBOXES_ASKED:
            break
        try:
            box = _mailbox(to)  # raises on a domain IDNA refuses
            if box in seen:
                continue
            seen.add(box)
            note_budget_shape("mail")  # the limits' reads, and any send, are mail work
            if await _may_mail(org, maker, to):
                admitted.append(to)
        except Exception as e:  # noqa: BLE001 — what the email tells is on file; it must not fail
            log.warning("%s: not sent: %s", what, type(e).__name__)
    return admitted


def _opens(namespace: str, kind: str | None) -> str:
    """The dashboard path that opens `namespace`: a collection in Documents, a repository
    in Repositories, a tracker namespace on its bug board, any other in Memories."""
    name = quote(namespace, safe="")
    if is_collection(namespace):
        # every build serves /library; the page moves it to /documents
        return f"/library?collection={name}"
    if kind == CODE_KIND:
        return f"/repositories?repo={name}"
    if kind in ("tracker", "qa"):  # a tracker row can carry either, as the dashboard reads
        return f"/graph?mode=patterns&namespace={name}"
    return f"/memories?namespace={name}"


async def _maker_stands(org: str, namespace: str, maker: str, made_at: int) -> bool:
    """Whether `maker` still stands behind a link made at `made_at` (Unix seconds), as a
    delegated token's creator stands behind it: `_maker_admin`, and neither they nor
    tokens of theirs that old are revoked."""
    return await _maker_admin(org, namespace, maker) and not _revoked(org, maker, made_at)


def _revoked(org: str, maker: str, made_at: int) -> bool:
    """Whether `maker`'s tokens as old as `made_at` are revoked, under the subject the
    token check reads (an end user's is `<org>/user:<id>`), by `org`'s own SCIM too."""
    key = end_user_revocation_subject(org, maker) if principal_id(maker, USER) else maker
    return is_revoked(key, issued_at=made_at, org=org)


async def _maker_admin(org: str, namespace: str, maker: str) -> bool:
    """Whether `maker`'s grants make them admin there (`authz.subject_grant_role`) and
    their account is active. Read as the gate's grant cache reads, past the admin grant of
    a namespace just registered on another replica, so a lagging read neither refuses the
    admin the gate let in nor lists their new link as stopped. A read that fails answers
    503, so a link is not given up for an outage."""
    reset()  # this decision's own reads, not an earlier one's in the request
    with own_write_reads():
        role = await subject_grant_role(org, namespace, maker)
        active = await creator_account_active(org, maker)
    if unreadable():
        raise BackendUnavailableError("the inviter's grants could not be read: try again")
    return role is not None and role.value >= Role.ADMIN.value and active


async def _invite(
    input: GrantsInviteInput, email: str, maker: str, kind: str
) -> GrantsInviteOutput:
    if not await _maker_stands(input.org, input.namespace, maker, int(time.time())):
        raise ValidationError(
            f"an invitation link stands on its maker's grants on {input.org}/{input.namespace}, "
            f"and those of {maker!r} do not make them admin there with an active account: an "
            "admin there through a grant invites them"
        )
    secret = domain.new_secret()
    now = datetime.now(UTC)
    invite = domain.Invite(
        org=input.org,
        namespace=input.namespace,
        invite_id=domain.invite_id(secret),
        email=email,
        role=input.role,
        created_by=maker,
        created_at=now,
        expires_at=int(now.timestamp()) + settings.invite_ttl_seconds,
    )
    # Mail goes only to an address a password account of the org signs in with, as its
    # sign-up typed it. Anyone else gets the link from the inviter. Asked before the row: a
    # read or a limit that fails fails the invitation, not a link left listed that nobody
    # was given.
    may_mail = (
        mail.can_send()
        and await namespaces_repo.holds_login_email(input.org, email)
        and await _may_mail(input.org, maker, email)
    )
    await invites_repo.put(invite)
    path = domain.link_path(input.org, input.namespace, secret)
    base = mail.link_base()
    url = f"{base}{path}" if base else ""
    emailed = may_mail and await mail.send_invite(
        email,
        inviter=_shown_name(invite.created_by),
        namespace=input.namespace,
        role=role_word(kind, input.role),
        url=url,
        expires_at=invite.expires_at,
    )
    return GrantsInviteOutput(
        outcome="invited",
        role=input.role,
        invite_id=invite.invite_id,
        link_path=path,
        url=url,
        expires_at=datetime.fromtimestamp(invite.expires_at, UTC),
        emailed=emailed,
    )


def _mailbox(email: str) -> str:
    """The key of an address's mail limit: its local part without a `+tag` or dots, which
    a provider may ignore, and its domain in IDNA's ASCII form, as the email is sent. Two
    people folded together share a limit, past which the link is still made."""
    local, _, host = email.lower().rpartition("@")
    box = local.split("+", 1)[0].replace(".", "")
    return f"{box}@{idna.encode(host).decode('ascii')}"


async def _may_mail(org: str, maker: str, email: str) -> bool:
    """Whether an invitation, notice or join request may be emailed on a server that sends
    mail: neither the org, the sender (keyed by subject, not by the name the mail shows)
    nor the mailbox is past its limit."""
    mailbox = _mailbox(email)
    # A mailbox or org at its limit is refused before the sender's attempt is counted,
    # and each limit before the next one's is.
    if await _mail_by_address.blocked(mailbox) or await _mail_by_org.blocked(org):
        return False
    return (
        await _mail_by_sender.allow(f"{org}/{maker}")
        and await _mail_by_org.allow(org)
        and await _mail_by_address.allow(mailbox)
    )


async def handle_grants_list_invites(input: GrantsListInvitesInput) -> GrantsListInvitesOutput:
    scope = ("grants.list_invites", input.org, input.namespace)
    after = decode_bound_cursor(input.cursor, scope) if input.cursor else None
    read = await invites_repo.open_on(
        input.org, input.namespace, int(time.time()), input.limit + 1, after=after
    )
    rows = read[: input.limit]
    # A link whose maker does not stand now admits nobody, and admits again once they
    # stand again (unless a cutoff of their tokens after it was made ended it), so it is
    # listed, marked, for an admin to cancel.
    admin = {
        m: await _maker_admin(input.org, input.namespace, m) for m in {r.created_by for r in rows}
    }
    next_cursor = None
    if len(read) > input.limit:
        next_cursor = encode_bound_cursor(scope, rows[-1].created_at, rows[-1].invite_id)
    return GrantsListInvitesOutput(
        rows=[
            _InviteEntry(
                invite_id=r.invite_id,
                email=r.email,
                role=role,
                created_by=r.created_by,
                created_at=r.created_at,
                expires_at=datetime.fromtimestamp(r.expires_at, UTC),
                stopped=not admin[r.created_by]
                or _revoked(input.org, r.created_by, int(r.created_at.timestamp())),
            )
            for r in rows
            if (role := _role(r.role)) is not None
        ],
        next_cursor=next_cursor,
        truncated=next_cursor is not None,
    )


async def handle_grants_cancel_invite(input: GrantsCancelInviteInput) -> GrantsCancelInviteOutput:
    async with invite_change(input.org, input.namespace, input.invite_id):
        invite = await invites_repo.get(input.org, input.namespace, input.invite_id)
        if invite is None:
            return GrantsCancelInviteOutput(cancelled=False)
        was_open = invite.is_open(int(time.time()))
        # An accepted one is closed too, so an accept whose grant then fails leaves it
        # closed rather than open again after the cancel.
        if was_open or invite.state == "accepted":
            await invites_repo.put(invite.cancelled())
    return GrantsCancelInviteOutput(cancelled=was_open)


def _accepter(org: str) -> str:
    """The signed-in person accepting: a service account, a principal, a trusted caller
    acting for someone or a token of another org is refused."""
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None or not auth.subject:
        raise ValidationError("sign in to accept an invitation")
    subject = str(auth.subject)
    if (
        auth.is_service_account
        # An on-behalf request carries its bearer's flag, not the person's: refused either way.
        or auth.impersonated_by
        or not has_aliases(subject)
        or is_reserved_subject(subject)
    ):
        raise ValidationError("an invitation is accepted by a person, signed in as themselves")
    if auth.org != org:
        raise ValidationError(
            f"this invitation is to {quoted_name(org)}: sign in to {quoted_name(org)} to accept it"
        )
    return subject


async def handle_grants_accept_invite(input: GrantsAcceptInviteInput) -> GrantsAcceptInviteOutput:
    subject = _accepter(input.org)
    invite_id = domain.invite_id(input.secret)
    # Read before the claim, so a secret no invitation holds costs no lease: a row is keyed
    # by its secret's hash, so none can appear for it meanwhile.
    if await invites_repo.get(input.org, input.namespace, invite_id) is None:
        raise NotFoundError(_GONE)
    spent: domain.Invite | None = None
    try:
        async with invite_change(input.org, input.namespace, invite_id):
            invite = await invites_repo.get(input.org, input.namespace, invite_id)
            role = None if invite is None else _role(invite.role)
            if invite is None or role is None:
                raise NotFoundError(_GONE)
            kind = await namespaces_repo.active_kind(input.org, input.namespace)
            if kind is None:
                raise NotFoundError(_GONE)
            if invite.accepted_by == subject:
                # The accepter again, after a reply that was lost (and maybe a cancel since):
                # the role they hold now, writing nothing, while it is at least the link's.
                # A lower one is not the invitation done: its grant failed with the link not
                # reopened, or was lowered or revoked since; either way the link is used.
                current = await _grant_now(invite, subject)
                if current is None or grant_rank(current.role) < grant_rank(role):
                    raise NotFoundError(_GONE)
                return GrantsAcceptInviteOutput(
                    namespace=input.namespace, role=current.role, kind=kind
                )
            if not invite.is_open(int(time.time())):
                raise NotFoundError(_GONE)
            made_at = int(invite.created_at.timestamp())
            if not await _maker_stands(invite.org, invite.namespace, invite.created_by, made_at):
                raise NotFoundError(_GONE)
            # Spent under the claim, before the grant: a link never lets two people in. The
            # grant takes its own claims after this one, as `grant_claims` orders them.
            spent = invite
            await invites_repo.put(invite.accepted(subject))
        held = await _grant(invite, role, subject)
    except BaseException:
        if spent is not None:
            await _reopen_after_failure(spent, subject)
        raise
    return GrantsAcceptInviteOutput(namespace=input.namespace, role=held, kind=kind)


async def _reopen_after_failure(invite: domain.Invite, subject: str) -> None:
    """`_reopen_unless_granted`, run to its end through a cancellation (anyio repeats one
    at every await); a reopen that fails leaves the link used."""
    try:
        await finish_cleanup(_reopen_unless_granted(invite, subject), name="invite.reopen")
    except Exception as e:  # noqa: BLE001 — the failure's error is the answer; link stays used
        log.warning(
            "invitation %s on %s/%s stays used after a failed accept: %s",
            log_value(invite.invite_id[:12]),
            log_value(invite.org),
            log_value(invite.namespace),
            type(e).__name__,
        )


async def _grant_now(invite: domain.Invite, subject: str) -> GrantState | None:
    """The accepter's active grant on the invitation's namespace, read under the subject
    `store_grant` writes it under. Called under the claim, so it reads with sequential
    consistency: right after the grant's own write, another replica may not have it yet."""
    from server.auth.aliases import canonical_subject

    granted_to = await canonical_subject(invite.org, subject)
    return await grants_repo.find_active_grant(invite.org, invite.namespace, granted_to)


async def _reopen_unless_granted(invite: domain.Invite, subject: str) -> None:
    """Open the link again after a failed grant, unless the grant landed before the
    failure (a lost reply, a step after the write): then it stays used. A read that fails
    raises, and the link stays used."""
    async with invite_change(invite.org, invite.namespace, invite.invite_id):
        held = await _grant_now(invite, subject)
        if held is not None and grant_rank(held.role) >= grant_rank(invite.role):
            return
        current = await invites_repo.get(invite.org, invite.namespace, invite.invite_id)
        if current is None or current.accepted_by != subject:
            return
        if (current.state, current.created_by) == ("accepted", invite.created_by):
            await invites_repo.put(invite)  # unchanged since the accept, but for it
        else:
            # Closed meanwhile (a cancel, or an erasure that took the maker off): it stays
            # closed, and names no accepter, since no grant landed.
            await invites_repo.put(current.unclaimed())


def invite_audit_subject(input: GrantsInviteInput, response: dict[str, Any]) -> dict[str, Any]:
    """What an invitation's audit row records: who got the role, or the invitation by the
    hash it is stored under, never the address it was made for."""
    out = {
        "org": input.org,
        "namespace": input.namespace,
        "role": response["role"],
        "outcome": response["outcome"],
    }
    if response["outcome"] == "granted":
        out["subject"] = response["subject"]
    else:
        out["invite_id"] = response["invite_id"]
    return out


def accept_audit_subject(
    input: GrantsAcceptInviteInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What an acceptance's audit row records, never the link's secret: the invitation
    spent, by the hash it is stored under, and the role the caller holds now."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "invite_id": domain.invite_id(input.secret),
        "role": response["role"],
    }


async def _grant(invite: domain.Invite, role: GrantRoleStr, subject: str) -> GrantRoleStr:
    """The invitation's role for `subject`, stamped as granted by its maker; a higher
    role they hold already stands."""
    try:
        await store_grant(
            GrantsCreateInput(
                org=invite.org, namespace=invite.namespace, subject=subject, role=role
            ),
            issuer=invite.created_by,
        )
    except GrantWouldDowngradeError as e:
        return _role(e.extra["current_role"]) or role
    return role


async def forget_maker(org: str, maker: str) -> int:
    """`maker` taken off every invitation they made in `org`, and each open one closed,
    for an erasure: no link stands on an erased admin. Returns the invitations changed."""
    changed = 0
    for found in await invites_repo.made_by(org, maker):
        async with invite_change(org, found.namespace, found.invite_id):
            invite = await invites_repo.get(org, found.namespace, found.invite_id)
            if invite is not None and invite.created_by == maker:
                await invites_repo.put(invite.forgotten())
                changed += 1
    return changed
