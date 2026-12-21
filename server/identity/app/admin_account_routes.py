"""The platform-admin API for accounts and bots: what `loom sso` and `loom bot`
do on the host, for an admin signed in from anywhere (`loom call`, the SDK)."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field

from server.auth import agents, machines, oauth, revocation, subject_revocation
from server.auth.jwt import AuthInfo
from server.core.ch import set_query_tag
from server.core.input_bounds import ClosedModel
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.principals import org_of_end_user_revocation, revocation_refusal
from server.identity.app import account_admin
from server.insights.app.admin_routes import (
    admit_org,
    admits_found_row,
    admitted_orgs,
    every_org_admits,
    refuse_unsendable_namespace,
    require_admin,
)

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_admin)])
# The verified admin (None with auth off); FastAPI runs the gate once per request.
Admin = Annotated[AuthInfo | None, Depends(require_admin)]


def _by(info: AuthInfo | None) -> str:
    return f"admin:{info.subject}" if info else "admin:local"


def _admit(info: AuthInfo | None) -> account_admin.Admit:
    """`admits_found_row` for each org an action finds its rows in, which its body does
    not name: an SSO account action naming no org spans every org, and a bot action acts
    in the bot's org. A row in an org that refuses the caller is answered as no row."""

    async def admit(org: str) -> bool:
        return await admits_found_row(info, org)

    return admit


def _may_name(info: AuthInfo | None) -> account_admin.Admit:
    """Whether a refusal may name a row of an org the route does not act in: the decision
    on the subject the token acts for there (`admitted_orgs`). What the cell refuses in
    that org is not asked, since nothing is done in it."""

    async def may_name(org: str) -> bool:
        return bool(await admitted_orgs(info, [org]))

    return may_name


def _only_a_person(info: AuthInfo | None, done: str, on_host: str) -> None:
    """Only a human admin may create lasting credentials or change human sign-in. A
    third-party client's session never gets here: it does not wield platform_admin
    (`AuthorizationClaims.wielded_roles`), so `require_admin` refuses it."""
    if info is None:
        return
    if info.is_service_account or info.subject.startswith("sa:"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "AUTH_INSUFFICIENT",
                "message": f"{done} by a person signed in to Loom as a platform admin, or on "
                f"the host (`{on_host}`), never with a service account's token",
            },
        )


# What a route that writes for every org answers a caller an org refuses. Each is one
# text for every body of its route and names no org, so it tells nothing of where a
# subject, an account or a bot has rows.
_ADOPT_CUTS_IN_EVERY_ORG = (
    "an adopt cuts off the tokens of the accounts' owners in every org, and an org refuses "
    "the subject this token acts for: send it with `keep_tokens`, as a caller every org "
    "admits, or run `loom sso adopt` on the host"
)
_BOT_ACTS_IN_EVERY_ORG = (
    "a platform-admin bot acts in every org, and an org refuses the subject this token acts "
    "for: register it as a person every org admits, or run `loom bot create --platform-admin` "
    "on the host"
)
_REVOCATION_HOLDS_IN_EVERY_ORG = (
    "a subject's revocation holds in every org, and an org refuses the subject this token "
    "acts for: send it as a caller every org admits, or run `loom revoke-token --subject` "
    "on the host"
)


async def _in_every_org(info: AuthInfo | None, message: str) -> None:
    """What holds in every org is written only for a caller every org admits
    (`every_org_admits`, which asks nothing with auth off and raises the 503 of orgs or a
    decision that cannot be read). Any other caller is answered `message`."""
    if not await every_org_admits(info):
        raise HTTPException(
            status_code=403, detail={"code": "AUTH_INSUFFICIENT", "message": message}
        )


def _invalid(e: ValueError) -> HTTPException:
    return HTTPException(status_code=422, detail={"code": "VALIDATION_FAILED", "message": str(e)})


class _Input(ClosedModel):
    """A misspelled field is refused, not dropped: a lost `skip` adopts the bot
    it meant to leave out, a lost `org` unlinks an email in every org."""


class AdoptInput(_Input):
    domain: str
    org: str = ""
    skip: list[str] = Field([], fail_fast=True)  # emails left out, e.g. bots'
    apply: bool = False
    keep_tokens: bool = False


@router.post("/v1/admin/sso.adopt")
async def sso_adopt(input: AdoptInput, info: Admin) -> dict[str, Any]:
    """The password accounts at a domain and why any is skipped; with `apply`,
    links the rest (see `loom sso adopt`).

    With no `org` the plan lists the accounts of every org that admits the subject the
    token acts for and reads its skip reasons over them together, so an address with
    accounts in two of those orgs is skipped. An account in an org that refuses the
    subject is not listed, and a `skip` email only such an org holds matches no account.
    The reason that an address already signs in with SSO is read across the deployment
    and names no org.

    An `apply` without `keep_tokens` cuts off the tokens of each owner it links, by a
    cutoff that names no org, so it is applied with auth off, or for a person every org
    admits (`every_org_admits`), since the route refuses a service account's token every
    `apply`; any other caller answers 403 `AUTH_INSUFFICIENT`, the same for every body
    whose org is active here and admits the caller, before the plan is read, and the
    orgs or a decision that cannot be read answer 503. The plan, and an `apply` with
    `keep_tokens`, write no cutoff."""
    set_query_tag("admin.sso_adopt")  # this route is not under the transports
    await admit_org(info, input.org, "adopt accounts in")
    if input.apply:
        _only_a_person(info, "accounts are adopted", "loom sso adopt")
        if not input.keep_tokens:
            await _in_every_org(info, _ADOPT_CUTS_IN_EVERY_ORG)
    try:
        plan = await account_admin.adopt_plan(
            input.domain, input.org, input.skip, admit=_admit(info)
        )
        linked = (
            await account_admin.adopt(plan, by=_by(info), keep_tokens=input.keep_tokens)
            if input.apply
            else 0
        )
    except ValueError as e:
        raise _invalid(e) from None
    return {
        "accounts": plan,
        "applied": input.apply,
        "linked": linked,
        # Also their service-account and MCP tokens: the CI that uses one breaks.
        "revokes_tokens": not input.keep_tokens,
    }


class EmailInput(_Input):
    email: str
    org: str = ""


class LinkInput(_Input):
    email: str
    org: str
    namespace: str


@router.post("/v1/admin/sso.link")
async def sso_link(input: LinkInput, info: Admin) -> dict[str, Any]:
    """Point one password account at the address its owner signs in with (see `loom sso link`).

    An address another account names is refused with a 422. It names that account where
    the account's org admits the subject the token acts for, and the address alone where
    it refuses."""
    await admit_org(info, input.org, "link an account in")
    refuse_unsendable_namespace(input.namespace)  # before the account is looked up by it
    _only_a_person(info, "an account is linked to an SSO address", "loom sso link")
    try:
        was, carried, elsewhere = await account_admin.link_account(
            input.email, input.org, input.namespace, by=_by(info), admit=_may_name(info)
        )
    except ValueError as e:
        raise _invalid(e) from None
    return {
        "linked": {"org": input.org, "namespace": input.namespace},
        "was": was,
        "carried_revoked": carried,
        # `was` names another account (its verified email) or another principal: its
        # grants stay theirs, and `carried_revoked` names the ones capped for this one.
        "elsewhere": elsewhere,
    }


@router.post("/v1/admin/sso.unlink")
async def sso_unlink(input: EmailInput, info: Admin) -> dict[str, Any]:
    """Detach the email's accounts from their SSO sign-in (see `loom sso unlink`).

    With no `org` the accounts of every org that admits the subject the token acts for
    are unlinked and listed; an account in an org that refuses it is passed over, as if
    the email had none there."""
    await admit_org(info, input.org, "unlink accounts in")
    _only_a_person(info, "an SSO link is undone", "loom sso unlink")
    accounts = await account_admin.unlink(input.email, input.org, by=_by(info), admit=_admit(info))
    return {"unlinked": [{"org": org, "namespace": ns} for org, ns in accounts]}


@router.post("/v1/admin/sso.password_link")
async def sso_password_link(input: EmailInput, info: Admin, request: Request) -> dict[str, Any]:
    """A one-time link (valid for `password_link_ttl_seconds`) that gives the email's SSO
    accounts a password.

    With no `org` only the accounts of the orgs that admit the subject the token acts for
    count: none answers as an email with no SSO account, and several orgs answer the 422
    that lists them."""
    await admit_org(info, input.org, "give accounts a password in")
    _only_a_person(info, "an SSO account is given a password", "loom sso password-link")
    try:
        code, namespaces = await account_admin.password_link(
            input.email, input.org, by=_by(info), admit=_admit(info)
        )
    except ValueError as e:
        raise _invalid(e) from None
    url = f"{oauth.issuer(request)}/oauth/set-password?code={code}"
    return {"url": url, "namespaces": namespaces}


class BotInput(_Input):
    name: str
    org: str
    namespace_roles: list[str] = Field(fail_fast=True)
    public_key_pem: str = ""
    generate_key: bool = False
    issuer: str = ""
    audience: str = ""
    claims: list[str] = Field([], fail_fast=True)
    agent_claim: str = ""
    jwks_uri: str = ""
    max_token_s: int = 3600
    max_agents: int = 1000
    max_access_token_s: int = machines.TOKEN_TTL
    # Its tokens carry platform_admin, which spans every org.
    platform_admin: bool = False
    replace: bool = False


@router.post("/v1/admin/bots.create")
async def bots_create(input: BotInput, info: Admin) -> dict[str, Any]:
    """Register a bot. With `generate_key` the answer carries its private key,
    once: Loom keeps only the public half. The org of the bot saved under the name,
    when another, is admitted too: the create moves the bot out of it.

    A name held by a bot of an org that refuses the subject the token acts for answers
    403 `AUTH_INSUFFICIENT`, with or without `replace`: the message names the bot and no
    org, and nothing is saved. The 422 of a name, or of a token, that another trust could
    take names that trust where its org admits the subject, and no trust where it
    refuses.

    The tokens of a bot with `platform_admin` act in every org, so it is registered with
    auth off, or for a caller every org admits (`every_org_admits`); any other caller
    answers 403 `AUTH_INSUFFICIENT`, the same for every body whose org admits the caller,
    before a key is generated or anything is saved, and the orgs or a decision that
    cannot be read answer 503. A bot without the role is decided in the org its body
    names and the org of a bot that holds its name."""
    set_query_tag("admin.bots_create")  # this route is not under the transports
    await admit_org(info, input.org, "register a bot in")
    if input.platform_admin:
        # A token that carries platform_admin must not mint itself a lasting
        # successor: a leaked token would become a permanent one.
        _only_a_person(info, "a platform-admin bot is registered", "loom bot create")
        await _in_every_org(info, _BOT_ACTS_IN_EVERY_ORG)
    if input.generate_key and input.public_key_pem:
        raise _invalid(ValueError("give a public key or ask for one to be generated, not both"))
    private, public = machines.generate_key() if input.generate_key else (b"", b"")
    try:
        bot = account_admin.bot_from(
            name=input.name,
            org=input.org,
            namespace_roles=input.namespace_roles,
            public_key_pem=public.decode() or input.public_key_pem,
            issuer=input.issuer,
            audience=input.audience,
            claims=input.claims,
            agent_claim=input.agent_claim,
            jwks_uri=input.jwks_uri,
            max_token_s=input.max_token_s,
            max_agents=input.max_agents,
            max_access_token_s=input.max_access_token_s,
            platform_admin=input.platform_admin,
        )
    except ValueError as e:
        raise _invalid(e) from None
    # Before anything is written and outside the `try` below: a refusal saves nothing.
    admitted = await account_admin.admit_bot_move(input.name, input.org, _admit(info))
    answer: dict[str, Any] = {"client_id": input.name, "subject": machines.subject(input.name)}
    if private:
        answer["private_key_pem"] = private.decode()
    try:
        await account_admin.create_bot(
            bot,
            by=_by(info),
            replace=input.replace,
            admitted=admitted,
            may_name=_may_name(info),
        )
    except ValueError as e:
        raise _invalid(e) from None
    except account_admin.SaveUnfinished as e:  # it may be saved: its only key must not be lost
        log.exception("bots.create %s may be half done", log_value(input.name))
        state = account_admin.unfinished_state(e.tokens_left)
        if not private:
            # Sent again as it was, a create without replace that did save finds its bot
            # and answers 422, so only a replace is retryable unchanged; no wait to name.
            detail = {
                "code": "BACKEND_UNAVAILABLE",
                "message": f"bot {input.name!r} {state}: send it again with replace",
                "outcome_unknown": True,
                "retryable": input.replace,
            }
            raise HTTPException(status_code=503, detail=detail) from e
        answer["warning"] = (
            f"the bot {state}: send this again with replace, or use the key it carries"
        )
    return answer


@router.post("/v1/admin/bots.list")
async def bots_list(info: Admin) -> dict[str, Any]:
    """The registered bots of the orgs the caller may read: each bot's namespaces and
    roles, key or issuer, and limits.

    An org in which the subject the token acts for is refused lists no bot, as if it
    held none; a decision that cannot be read in one org answers 503. A listed bot is
    the registry's row as it is saved: a role on a restricted namespace is listed like
    any other. A registration with a role there admits no bot without a live direct
    grant on its token's own subject, so the listing reads no classification and no
    grant.
    """
    rows = await machines.listed()
    # The registry read has no limit, so no page is cut before the orgs are decided.
    readable = set(await admitted_orgs(info, (r["org"] for r in rows)))
    rows = [r for r in rows if r["org"] in readable]
    return {
        "bots": [
            {
                "name": r["name"],
                "org": r["org"],
                "active": bool(r["active"]),
                "namespace_roles": [f"{ns}={role}" for ns, role in r["ns_roles"]],
                "key": bool(r["has_key"]),
                "issuer": r["issuer"],
                "audience": r["audience"],
                "claims": dict(r["claims"]),
                "agent_claim": r["agent_claim"],
                "jwks_uri": r["jwks_uri"],
                "max_token_s": int(r["max_token_s"]),
                "max_agents": int(r["max_agents"]),
                "max_access_token_s": int(r["max_access_token_s"]),
                "platform_admin": bool(r.get("platform_admin", 0)),
                "updated_by": r["updated_by"],
            }
            for r in rows
        ]
    }


class NameInput(_Input):
    name: str


@router.post("/v1/admin/bots.disable")
async def bots_disable(input: NameInput, info: Admin) -> dict[str, Any]:
    """Disable a bot: its proofs are refused and the tokens it holds revoked.

    `disabled` is false for a name no bot holds, and for a bot of an org that refuses
    the subject the token acts for, which is left as it is."""
    try:
        disabled = await account_admin.disable_bot(input.name, by=_by(info), admit=_admit(info))
    except ValueError as e:
        raise _invalid(e) from None
    return {"disabled": disabled}


class ProvisionAgentInput(_Input):
    name: str
    agent: str


@router.post("/v1/admin/bots.provision_agent")
async def bots_provision_agent(input: ProvisionAgentInput, info: Admin) -> dict[str, Any]:
    """Make the namespace of a trust's agent before its first exchange, as that
    exchange would, so grants can name the agent first.

    `name` is a bot registered with an agent claim, `agent` the value its
    workloads' claim will carry. The namespace counts against the trust's
    `max_agents`; a repeat changes nothing. A trust of an org that refuses the subject
    the token acts for answers the 422 of a name no trust holds.
    """
    set_query_tag("admin.bots_provision_agent")  # this route is not under the transports
    try:
        org, namespace = await account_admin.provision_agent(
            input.name, input.agent, by=_by(info), admit=_admit(info)
        )
    except ValueError as e:
        raise _invalid(e) from None
    return {"org": org, "namespace": namespace, "subject": agents.subject(input.name, input.agent)}


class RevokeSubjectInput(_Input):
    org: str
    subject: str
    reason: str = ""
    # Only the tokens issued before this instant (RFC 3339, with its offset); omitted: all.
    issued_before: datetime | None = None


@router.post("/v1/admin/revoke_subject")
async def revoke_subject(input: RevokeSubjectInput, info: Admin) -> dict[str, Any]:
    """Revoke every token and sign-in session of a subject, in every org and for
    good, and list the tokens it made revoked (see `loom revoke-token --subject`).

    Outright by default; with `issued_before`, only those issued before it on any
    replica (to its next second, plus the clock skew replicas may have; an
    instant ahead of the server counts as now), so a later sign-in works. A
    revocation already there is never weakened: a cutoff is recorded beside the
    subject's own revocation and only ever moves later. The spellings `org`'s
    directory pairs with the subject, its email verified or not, are revoked with
    it: a person's email and the login handle of each account naming it. `org` is
    also where the audit rows land; an end user's subject, `<org>/user:<id>`, must
    name it. `sessions` and `tokens` count the sign-in sessions and the tokens made
    by those subjects that the revocation ends, so a repeat answers the same.

    A subject's own revocation and its cutoff name no org, so they are written with
    auth off, or for a caller every org admits (`every_org_admits`); any other caller
    answers 403 `AUTH_INSUFFICIENT`, the same for every subject and `issued_before` that
    are valid (422 otherwise), in a body whose org is active here and admits the caller,
    and the orgs or a decision that cannot be read answer 503. An end user's key names
    its org, so it is decided in that org alone and revoked alone, with no spelling of
    the directory.
    """
    set_query_tag("admin.revoke_subject")  # this route is not under the transports
    org, subject = input.org, input.subject.strip()
    if not org.strip() or "*" in org or org != org.strip():
        # Asked before the org is measured: the name is written as a refusal writes one.
        raise _invalid(ValueError(f"org must name one org, got {quoted_name(org)}"))
    await admit_org(info, org, "revoke a subject in")
    problem = revocation_refusal(subject)
    if input.issued_before is not None and input.issued_before.tzinfo is None:
        problem = "issued_before needs its UTC offset (RFC 3339), e.g. 2026-01-31T12:00:00Z"
    end_user_org = org_of_end_user_revocation(subject)
    if problem is None and end_user_org and end_user_org != org:
        problem = f"an end user's revocation is their org's: send org {quoted_name(end_user_org)}"
    if problem:
        raise _invalid(ValueError(problem))
    if not end_user_org:
        await _in_every_org(info, _REVOCATION_HOLDS_IN_EVERY_ORG)
    # Taken once: an instant ahead of the server is clamped to its clock.
    at = None if input.issued_before is None else subject_revocation.cutoff(input.issued_before)
    if end_user_org:
        # An end user's key is revoked alone: a subject the directory pairs with it names no org.
        revoked = await subject_revocation.revoke_subject(
            subject, by=_by(info), org=org, reason=input.reason, at=at
        )
        done = [(subject, revoked)]
    else:
        done = await subject_revocation.revoke_in_org(
            org, subject, by=_by(info), reason=input.reason, at=at
        )
    return {
        "subjects": [s for s, _ in done],
        "org": org,
        "revoked_at": max(d.row["revoked_at"] for _, d in done),
        "reason": input.reason,
        # The cutoff in force for the subjects not revoked outright, the earliest
        # when theirs differ: the one asked for, or a later one set before.
        "issued_before": None if at is None else _earliest(d.cutoff for _, d in done),
        # The subjects revoked outright now: all of them after an outright
        # request, and after a cutoff those an outright revocation still holds.
        "outright": [s for s, d in done if d.outright],
        "sessions": sum(d.sessions for _, d in done),
        "tokens": sum(d.tokens for _, d in done),
    }


def _earliest(cutoffs: Iterable[datetime | None]) -> datetime | None:
    """The earliest of the cutoffs in force; None when every subject is revoked outright."""
    return min((c for c in cutoffs if c is not None), default=None)


@router.get("/v1/admin/revocations")
async def revocations(
    info: Admin,
    subject: str | None = None,
    since: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=10000)] = 1000,
) -> dict[str, Any]:
    """The unexpired revocations the caller may read, newest first, at most `limit`
    (1000 by default); `?subject=` narrows them to one subject's own row, an operator
    cutoff's, SCIM's, and its org admin removals and org SCIM revocations, `?since=` to
    those written since (see `loom revoke-token --list`).

    A row that names an org (an org admin removal there, an org's own SCIM revocation, or
    a revocation of one of its end users, `<org>/user:<id>`) is left out when the subject
    the token acts for is refused in that org, before `limit` is applied. So is a row of a
    registered bot (`sa:<name>`) or of one of its agents (`sa:<name>:<agent>`), under its
    own key, an operator cutoff's or SCIM's, and a row such a bot or agent revoked (its
    `revoked_by`): a row is the org's whose bot its key or its revoker names, the org the
    bot is registered in. A row that names no org and no registered bot is always listed,
    an `sa:` subject that is no registered bot's among them (a person's own token, a
    subject minted by hand). A decision that cannot be read in one org answers 503."""
    if since is not None and since.tzinfo is None:
        raise _invalid(ValueError("since needs its UTC offset (RFC 3339)"))
    narrowed = None if subject is None else subject.strip()
    orgs = None  # auth off: no subject to decide for
    if info is not None:
        orgs = await admitted_orgs(info, await revocation.named_orgs(narrowed, since=since))
    rows = await revocation.list_active(narrowed, since=since, limit=limit, orgs=orgs)
    return {"revocations": rows}
