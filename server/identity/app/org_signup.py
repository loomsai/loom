"""Self-service org sign-up (docs/architecture/cells.md, "Self-service sign-up"), on the
first cell of a router, or with no router under the ClickHouse authority, while
`self_signup_new_org` is on.

`POST /v1/auth/org-signup` names an org and an email and mails a link; nothing is written to
the org directory and the name is not held. The link's `GET /org/signup/verify` changes
nothing (mail scanners open links): its page posts the link back, and only that POST creates
the org, origin `self_service`, with an owner claim for the verified email, and shows the
claim. The link is the org, the display name, the email, its expiry and a nonce, sealed
under the root secret, so a URL log holds no email; the create's request hash covers the
nonce, never the email. A second POST of one link answers the org it created without the
claim, counting no limit: whoever reads the link in a log later gets no claim.

These routes mint no token and make no account, so they skip self-signup's gate: the owner's
account is made only at the claim's redeem, through the deployment's own sign-in method.
Every limit counts something a caller pays for: the link send counts the address and the
mailbox, and the org-count limits are admitted only in the POST of a verified link.
"""

from __future__ import annotations

import html
import json
import logging
import secrets
import time
import unicodedata
from typing import Any
from urllib.parse import urlencode

import idna
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from server.auth import attempts, local_orgs, oauth, org_claims, tenancy
from server.auth.attempts import Attempts, client_address
from server.auth.self_signup import human_signups, valid_signup_email
from server.core import cell, org_admins, org_names, pg
from server.core.ch import set_query_tag
from server.core.errors import LoomServerError, NotFoundError
from server.core.listed_names import quoted_name
from server.core.secrets_at_rest import open_sealed, seal
from server.identity.app import mail
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)
router = APIRouter()

VERIFY_PATH = "/org/signup/verify"
_LINK_PURPOSE = "org_signup_link"
LINK_TTL_S = 24 * 3600  # not a setting: the 24-hour window every org-count limit counts in
_ACTOR = "self-service sign-up"  # the router's audit actor: no email reaches the directory
# Providers whose mailboxes ignore dots in the local part, each alias folded to one domain.
# A fact about those providers, not a tunable.
DOT_BLIND_DOMAINS = {"gmail.com": "gmail.com", "googlemail.com": "gmail.com"}
_mails = Attempts("signup.org.mail", 10, 3600)
_TITLE = "Create a Loom org"


class OrgSignupInput(BaseModel):
    org: str = Field(min_length=1, max_length=63)
    display_name: str = Field(default="", max_length=org_names.DISPLAY_NAME_MAX_BYTES)
    email: str = Field(min_length=3, max_length=320)


def mailbox_key(email: str) -> str:
    """The mailbox an address delivers to, which every per-email limit counts: NFKC,
    trimmed and lowercased, the domain as its IDNA A-label, a `+tag` dropped, and dots
    dropped at a provider that ignores them."""
    local, _, domain = unicodedata.normalize("NFKC", email).strip().lower().rpartition("@")
    try:
        domain = idna.encode(domain, uts46=True).decode("ascii")
    except idna.IDNAError:
        pass  # refused by valid_signup_email before any limit counts it
    local = local.split("+", 1)[0]
    if domain in DOT_BLIND_DOMAINS:
        local, domain = local.replace(".", ""), DOT_BLIND_DOMAINS[domain]
    return f"{local}@{domain}"


def _refused(status: int, *, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _gate() -> None:
    """The routes' one gate: on, on the first cell or with no router, with mail, and under
    the Postgres authority with both default org limits set."""
    here = org_admins.local() or (bool(settings.cell) and cell.is_first() is not False)
    if not settings.self_signup_new_org or not here:
        raise _refused(
            404,
            code="ORG_SIGNUP_DISABLED",
            message="org sign-up is off; ask a platform admin for an org",
        )
    if pg.enabled() and not (
        settings.org_default_max_memories and settings.org_default_max_documents
    ):
        # Every org signed up under the Postgres authority is held to the default limits:
        # both are set. A ClickHouse-only deployment holds an org to neither.
        raise _refused(
            503,
            code="ORG_SIGNUP_NEEDS_QUOTA",
            message="org sign-up needs LOOM_ORG_DEFAULT_MAX_MEMORIES and "
            "LOOM_ORG_DEFAULT_MAX_DOCUMENTS set; ask the operator",
        )
    if settings.cell and cell.is_first() is None:
        raise _refused(503, code="BACKEND_UNAVAILABLE", message="this cell is starting; retry")
    if not mail.can_send():
        raise _refused(
            503, code="MAIL_UNAVAILABLE", message="this deployment cannot send email right now"
        )


def link_token(org: str, display_name: str, email: str) -> str:
    payload = {
        "org": org,
        "display_name": display_name,
        "email": email,
        "exp": int(time.time()) + LINK_TTL_S,
        "nonce": secrets.token_urlsafe(32),
    }
    return seal(_LINK_PURPOSE, json.dumps(payload, separators=(",", ":")))


def opened(token: str) -> dict[str, Any] | None:
    """The link's fields while it opens under the root secret and is unexpired, else None."""
    payload = open_sealed(_LINK_PURPOSE, token)
    if payload is None:
        return None
    fields: dict[str, Any] = json.loads(payload)
    return fields if fields["exp"] > time.time() else None


@router.post("/v1/auth/org-signup", status_code=202)
async def org_signup(input: OrgSignupInput, request: Request) -> dict[str, bool]:
    """Mail a link that creates org `org` for `email` once opened and confirmed."""
    set_query_tag("auth.org_signup")
    _gate()
    shown = input.display_name or input.org
    reason = org_names.chosen_refusal(input.org, org_names.reserved())
    if reason := reason or org_names.display_name_refusal(shown):
        raise _refused(400, code="VALIDATION_FAILED", message=reason)
    email = input.email.strip()
    if not valid_signup_email(email.lower()):
        raise _refused(400, code="INVALID_EMAIL", message="email must be a valid address")
    gates = [(human_signups, client_address(request)), (_mails, mailbox_key(email))]
    if not await attempts.allow_all(gates):
        raise _refused(
            429, code="RATE_LIMITED", message="too many sign-ups from here or for this email"
        )
    if await _taken(input.org):
        raise _refused(
            409,
            code="ORG_EXISTS",
            message=f"org {quoted_name(input.org)} exists; pick another name",
        )
    query = urlencode({"token": link_token(input.org, shown, email)})
    url = f"{mail.link_base()}{VERIFY_PATH}?{query}"
    if not await mail.send_org_signup(email, org=input.org, url=url):
        raise _refused(503, code="MAIL_UNAVAILABLE", message="the email was not sent; retry")
    return {"sent": True}


async def _taken(org: str) -> bool:
    """Whether `org` is placed, or with no router in use."""
    if org_admins.local():
        return await local_orgs.in_use(org)
    path = f"/cells/v1/cells/{settings.cell}/placement"
    placed = await tenancy.ask_router(org, "placement read", "GET", path, params={"org": org})
    return placed.get("cell") is not None


def _page(body: str, status: int = 200) -> Response:
    return oauth.html_page(_TITLE, body, status)


def _expired() -> Response:
    return _page("<h2>This link has expired</h2><p>Sign up again to get a new one.</p>", 400)


@router.get(VERIFY_PATH)
async def verify_page(request: Request) -> Response:
    """The confirmation page; it changes nothing."""
    _gate()
    token = request.query_params.get("token", "")
    link = opened(token)
    if link is None:
        return _expired()
    return _page(
        f"<h2>{_TITLE}</h2><p>Create the org <b>{html.escape(link['org'])}</b> for "
        f"{html.escape(link['email'])}?</p>"
        f'<form method="post" action="{VERIFY_PATH}">'
        f'<input type="hidden" name="token" value="{html.escape(token)}">'
        '<button type="submit">Create the org</button></form>'
    )


def _limits(email: str) -> list[tuple[Attempts, str]]:
    """The 24-hour org-count limits of a sign-up for `email`; a limit set to 0 is off."""
    key = mailbox_key(email)
    domain = key.rpartition("@")[2]
    gates = []
    if settings.self_signup_orgs_per_identity:
        limit = settings.self_signup_orgs_per_identity
        gates.append((Attempts("signup.org.identity", limit, LINK_TTL_S), key))
    shared = domain in {
        d.strip().lower() for d in settings.self_signup_shared_email_domains.split(",")
    }
    if settings.self_signup_orgs_per_domain and not shared:
        limit = settings.self_signup_orgs_per_domain
        gates.append((Attempts("signup.org.domain", limit, LINK_TTL_S), domain))
    return gates


@router.post(VERIFY_PATH)
async def verify(request: Request) -> Response:
    """Create the org a verified link names, or answer the one it created."""
    set_query_tag("auth.org_signup")
    _gate()
    link = opened((await oauth.form_body(request)).get("token", ""))
    if link is None:
        return _expired()
    org, shown, email, nonce = (link[k] for k in ("org", "display_name", "email", "nonce"))
    digest = org_names.request_hash(org, shown, "self_service", nonce).hex()
    try:
        row = await org_claims.directory_row(org)
    except NotFoundError:
        row = None
    if row is not None:
        if row["request_hash"] != digest:
            return _page(f"<h2>Org {html.escape(org)} exists</h2><p>Sign up for another.</p>", 409)
        return _claim_page(org, email, "")  # the first POST of this link showed the claim
    if refused := await _admitted(email, client_address(request)):
        return refused
    try:
        row, claim = await org_claims.create(
            org, shown, "self_service", _ACTOR, email=email, nonce=nonce
        )
    except LoomServerError as e:
        if e.code == "ORG_EXISTS":
            return _page(f"<h2>Org {html.escape(org)} exists</h2><p>Sign up for another.</p>", 409)
        raise
    metrics.record_org_signup()
    # An org the router placed on another cell is claimed at that cell's host: this page
    # links to its claim form, since this server refuses a form posting across sites.
    elsewhere = row.get("host", "") if row.get("cell", "") != settings.cell else ""
    return _claim_page(org, email, claim, elsewhere)


async def _admitted(email: str, address: str) -> Response | None:
    """The page refusing a first POST of a link, or None: an email that already reaches an
    account under SSO (its owner could not redeem the claim), or a limit. Under
    `oidc_jit_org_mode=personal` a sign-in resolves in the org it names, so an account in
    another org does not stop its owner redeeming a new one."""
    from server.auth import identity_index

    if settings.oauth_login_provider == "oidc" and not identity_index.personal():
        from server.auth import sso_links
        from server.auth.login import resolve_identity_for_email

        ident = email.strip().lower()
        if await resolve_identity_for_email(ident) or await sso_links.reaching(ident):
            return _page(
                "<h2>This email already has a Loom account</h2><p>One email signs in to one "
                "account: sign up with an email that has not signed in here yet.</p>",
                409,
            )
    daily = _limits(email)
    busy = _page("<h2>Too many sign-ups</h2><p>Try again tomorrow.</p>", 429)
    for gate, key in daily:
        if await gate.blocked(key):
            return busy
    if not await human_signups.allow(address):
        return busy
    if daily and not await attempts.allow_all(daily):
        return busy
    return None


def _claim_page(org: str, email: str, claim: str, host: str = "") -> Response:
    """The page a link's create answers: the claim, shown once, and a form posting it to
    this host's landing, or with `host` a link to the claim form on the org's cell."""
    if not claim:
        return _page(
            f"<h2>Org {html.escape(org)} was created</h2><p>Its owner claim is shown only "
            "when this link creates the org. If you do not have it, a platform admin can "
            "reissue it.</p>"
        )
    shown = (
        f"<h2>Org {html.escape(org)} was created</h2><p>Its owner claim, shown once:</p>"
        f"<p><code>{html.escape(claim)}</code></p>"
    )
    if host:
        url = html.escape(f"https://{host}{org_claims.CLAIM_PATH}")
        return _page(
            f"{shown}<p>Your org is served at <b>{html.escape(host)}</b>. Open "
            f'<a href="{url}">its claim form</a> and enter the org, this claim and '
            f"{html.escape(email)}; you sign in there from then on.</p>"
        )
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{html.escape(v)}">'
        for k, v in (("org", org), ("claim", claim), ("email", email))
    )
    return _page(
        f'{shown}<form method="post" action="{org_claims.CLAIM_PATH}">{hidden}'
        '<button type="submit">Claim it now</button></form>'
    )


def attach(app: Any) -> None:
    app.include_router(router)
