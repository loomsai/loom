"""Platform sign-in through the deployment's IdP on a deployment of cells
(docs/architecture/cells.md, "Platform sign-in"), the part of the OIDC callback that
oauth.py hands on:

- the org-host hand-off: an org host's sign-in runs its IdP round trip on the cell host,
  whose callback the IdP calls, and takes the verified email back under a ticket that only
  the starting browser's cookie redeems;
- under `oidc_jit_org_mode=personal`, a cell host's choice of org from the router's
  email-to-org index (`identity_index`): the person's one verified org, a chooser, the org
  that verified their email's domain, or, on the shared host, a new org of their own.

Each ends in oauth.py's own sign-in steps, from whose callback it is reached.
"""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from server.auth import claims, device, identity_index, oauth, oidc, org_connections, org_host
from server.auth.attempts import address_key, client_address
from server.auth.oauth_store import PENDING_TTL, UPSTREAM_PURPOSE, token_id
from server.core import cell
from server.core.errors import LoomServerError
from server.core.secrets_at_rest import open_sealed, seal, unseal
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)

router = APIRouter()

# The org-host hand-off (docs/architecture/cells.md, "Platform sign-in"). The deployment's
# IdP calls back on the cell host only (`_oidc_callback_url`), so a sign-in an org host
# starts runs its round trip there: the org host seals the sign-in in its own cookie with a
# random binder, the cell host's round trip carries only the binder's hash, and its verified
# email comes back to the org host under a ticket that only the starting browser's cookie
# redeems.
_HANDOFF_PURPOSE = "org host sign-in hand-off"
_BINDER_HASH = re.compile(r"[0-9a-f]{64}")
# The one prompt a hand-off carries to the cell host (`p`): ask for credentials.
_LOGIN = "login"
# Answers of an IdP asked with prompt=none that it needs the person: start once more.
NEEDS_THE_PERSON = frozenset(
    {"login_required", "interaction_required", "account_selection_required", "consent_required"}
)


def _handoff_cookie(b: str) -> str:
    """The org host's cookie of the hand-off whose binder hashes to `b`."""
    return f"loom_handoff_{b[:16]}"


def start_hand_off(org: str, kind: str, data: dict[str, str], prompt: str = "") -> Response:
    """The org host's start: its sign-in sealed in a cookie here, then the cell host's
    `/oauth/platform` with the binder's hash, and `p=login` when `prompt` is `login`, the
    one prompt it carries. It writes nothing on the server."""
    binder = secrets.token_urlsafe(32)
    b = token_id(binder)
    record = {
        **data,
        "kind": kind,
        "host_org": org,
        "binder": binder,
        "exp": int(time.time()) + PENDING_TTL,
    }
    cookie = seal(_HANDOFF_PURPOSE, json.dumps(record))
    if len(cookie) > oauth.COOKIE_MAX:
        raise oauth.OAuthError("invalid_request", description="sign-in parameters too long")
    offline = "1" if oauth.refreshes(kind, data) else "0"
    asks = {"p": _LOGIN} if prompt == _LOGIN else {}
    query = urlencode({"org": org, "b": b, "offline": offline, **asks})
    response = RedirectResponse(
        f"{settings.oauth_issuer.rstrip('/')}/oauth/platform?{query}", status_code=303
    )
    response.set_cookie(
        _handoff_cookie(b),
        cookie,
        max_age=PENDING_TTL,
        path="/oauth/handoff",
        secure=org_host.origin(org).startswith("https://"),
        httponly=True,
        samesite="lax",  # sent on the cell host's top-level redirect back
    )
    return response


@router.get("/oauth/platform")
async def platform_sign_in(request: Request) -> Response:
    """The cell host's half of an org host's hand-off: the IdP round trip for `org`, whose
    host holds the binder hashed as `b`. It asks the IdP not to show anything first
    (prompt=none), since the person usually signed in there a moment ago, unless `p` is
    `login`: then it asks for credentials (an alias proof's sign-in as the alias) and keeps
    `p` for a restart. Any other `p` is ignored."""
    org = request.query_params.get("org", "")
    b = request.query_params.get("b", "")
    if (
        settings.oauth_login_provider != "oidc"
        or org_host.current()
        or not _BINDER_HASH.fullmatch(b)
        or not org_host.serves(org)
    ):
        raise oauth.OAuthError("invalid_request", 404, description="no such sign-in")
    offline = "1" if request.query_params.get("offline") == "1" else "0"
    if request.query_params.get("p") == _LOGIN:
        return await oauth.start_oidc_login(
            "org_host",
            client_address(request),
            prompt=_LOGIN,
            org=org,
            b=b,
            offline=offline,
            p=_LOGIN,
        )
    return await oauth.start_oidc_login(
        "org_host", client_address(request), prompt="none", org=org, b=b, offline=offline
    )


async def hand_to_org_host(
    pending: dict[str, Any], email: str, id_claims: dict[str, Any], upstream: str
) -> Response:
    """The cell host's end of the hand-off: what the IdP vouched for, saved under a ticket
    the org host redeems with its own cookie (`finish_hand_off`)."""
    if not email:
        await oauth.signin_denied(str(id_claims.get("email") or ""), "verified email required")
        await oidc.revoke(upstream)
        return oauth.denied_page("verified email required; ask your Loom operator for access")
    ticket = secrets.token_urlsafe(32)
    hd, iss = id_claims.get("hd"), id_claims.get("iss")
    try:
        await oauth.store.save_pending(
            token_id(ticket),
            {
                "kind": "handoff",
                "org": pending["org"],
                "b": pending["b"],
                "email": email,
                "iss": iss if isinstance(iss, str) else "",
                "hd": hd if isinstance(hd, str) else "",
                "matched_admin_group": pending.get("matched_admin_group", ""),
                "upstream_refresh": seal(UPSTREAM_PURPOSE, upstream),
            },
        )
    except claims.Busy:
        await oidc.revoke(upstream)
        return oauth.sign_in_unavailable(oauth.restart_url(pending))
    query = urlencode({"ticket": ticket})
    return RedirectResponse(
        f"{org_host.origin(pending['org'])}/oauth/handoff?{query}", status_code=303
    )


@router.get("/oauth/handoff")
async def finish_hand_off(request: Request) -> Response:
    """The org host's end of the hand-off: the sign-in this browser started here, finished
    as a callback here would finish it. The ticket alone (from a log, a forwarded link)
    finishes nothing without the cookie the start set in the same browser."""
    org = org_host.current()
    ticket = request.query_params.get("ticket", "")
    held = await oauth.store.pending(token_id(ticket)) if org and ticket else None
    if held is None or held.get("kind") != "handoff" or held.get("org") != org:
        return oauth.expired_sign_in()
    cookie = _handoff_cookie(held["b"])
    raw = open_sealed(_HANDOFF_PURPOSE, request.cookies.get(cookie, ""))
    started: dict[str, Any] | None = json.loads(raw) if raw else None
    if (
        started is None
        or started.get("host_org") != org
        or started["exp"] < int(time.time())
        or not secrets.compare_digest(token_id(started["binder"]), held["b"])
    ):
        return oauth.expired_sign_in()
    if await oauth.store.take_pending(token_id(ticket)) is None:
        return oauth.expired_sign_in()  # the other load of the ticket carries on
    upstream = unseal(UPSTREAM_PURPOSE, held["upstream_refresh"])
    pending = {k: v for k, v in started.items() if k not in ("binder", "host_org")}
    pending["matched_admin_group"], pending["hd"] = held["matched_admin_group"], held["hd"]
    if pending["kind"] == "org_claim":
        from server.auth import org_claims

        response = await org_claims.finish_oidc(pending, held["email"], upstream)
    elif pending["kind"] == "alias_confirm":
        from server.auth import alias_proof

        response = await alias_proof.finish_oidc(pending, held["email"], upstream)
    else:
        vouched = {"email": held["email"], "iss": held["iss"], "hd": held["hd"]}
        response = await oauth.finish_sign_in(
            {**pending, "org": org}, held["email"], vouched, upstream
        )
    response.delete_cookie(cookie, path="/oauth/handoff")
    return response


def routes(pending: dict[str, Any]) -> bool:
    """Whether a platform sign-in picks its org from the router's index: under
    `oidc_jit_org_mode=personal`, one that names no org yet. The router answers the first
    cell, the shared host, with every org, and a later cell with its own, so a device or a
    client sent to a later cell's host signs in to the org it is sent for."""
    via = org_connections.Via.from_pending(pending)
    return identity_index.personal() and not via.connection_id and not pending.get("org")


def _shared_host() -> bool:
    """Whether this is the first cell, whose host alone makes personal orgs."""
    return cell.is_first() is not False


async def route_platform_sign_in(
    address: str, pending: dict[str, Any], email: str, id_claims: dict[str, Any], upstream: str
) -> Response:
    """A cell host's choice of org for a verified email (docs/architecture/cells.md,
    "Platform sign-in"): its one verified org; a chooser when it has several, or an
    invitation, which never routes a sign-in on its own; else the org that verified the
    email's domain, where the IdP is trusted for it (`identity_index.joins_by_domain`);
    else, on the shared host, a new org of its own. A later cell's index rows and domain
    org are its own orgs'; with none it resolves the accounts of its orgs, as under
    `fixed`, and makes no org. A row of a password-only account is not verified, so it
    sends nobody to its org."""
    try:
        reach = await identity_index.lookup(email)
    except LoomServerError as e:
        log.warning("oidc callback: the email-to-org index did not answer: %s", e.code)
        await oidc.revoke(upstream)
        return oauth.sign_in_unavailable(oauth.restart_url(pending))
    verified = [r for r in reach.orgs if r["verified"]]
    invited = [r for r in reach.orgs if r["role"] == "invited"]
    hd, iss = id_claims.get("hd"), id_claims.get("iss")
    vouched = {
        "email": email,
        "iss": iss if isinstance(iss, str) else "",
        "hd": hd if isinstance(hd, str) else "",
    }
    # The domain's org stands where a new org of the person's own would: only while no
    # verified row routes them.
    domain = None
    if not verified and identity_index.joins_by_domain(email, vouched["hd"]):
        domain = reach.domain
    if len(verified) == 1 and not invited:
        return await _land(pending, verified[0], email, vouched, upstream)
    if verified or invited:
        return await _offer_choice(pending, email, vouched, upstream, verified + invited, domain)
    if domain is not None:
        return await _land(pending, domain, email, vouched, upstream)
    if not _shared_host():
        return await oauth.finish_sign_in(pending, email, id_claims, upstream)
    return await _land_new(address, pending, email, vouched, upstream)


async def _land_new(
    address: str, pending: dict[str, Any], email: str, vouched: dict[str, Any], upstream: str
) -> Response:
    """Sign in to the person's own org, made on first ask: under the deployment's email
    domains, and at most `HUMAN_SIGNUPS_PER_HOUR` an hour from one address (`address`, as
    `address_key` counts it)."""
    from server.auth.self_signup import human_signups

    allowed = settings.oidc_jit_email_domains_set
    domain = email.rsplit("@", 1)[-1].strip().lower()
    if allowed and domain not in allowed:
        return await oauth.no_account(pending, None, email, vouched, upstream, oidc.env())
    if not await human_signups.allow(address):
        await oidc.revoke(upstream)
        return oauth.html_page(
            "Sign in to Loom",
            "<h2>Too many sign-ups from here</h2><p>Try again in an hour.</p>",
            429,
            headers={"Retry-After": "3600"},
        )
    try:
        row = await identity_index.personal_org(email)
    except LoomServerError as e:
        log.warning("oidc callback: no personal org was made: %s", e.code)
        await oidc.revoke(upstream)
        return oauth.sign_in_unavailable(oauth.restart_url(pending))
    if row.get("created"):
        metrics.record_jit_org_created()
    return await _land(pending, row, email, vouched, upstream)


def _cell_origin(host: str) -> str:
    """A cell's own host, in the scheme of LOOM_PUBLIC_BASE_URL."""
    return f"{urlsplit(settings.public_base_url).scheme or 'https'}://{host}"


def _hosted(row: dict[str, Any]) -> bool:
    """Whether `row`'s org signs in at an org host of its own, not at its cell's host."""
    return bool(org_host.suffix()) and not row["legacy_name"]


def _org_address(row: dict[str, Any]) -> str:
    """Where `row`'s org signs in: its org host, else its cell's host."""
    return org_host.origin(row["org"]) if _hosted(row) else _cell_origin(row["host"])


def sign_in_link(row: dict[str, Any]) -> str:
    """The page a person signs in to `row`'s org from: its org host's dashboard, else its
    cell host's SSO start naming the org."""
    if _hosted(row):
        return f"{_org_address(row)}/"
    return f"{_org_address(row)}/oauth/sso?{urlencode({'org': row['org']})}"


async def _land(
    pending: dict[str, Any], row: dict[str, Any], email: str, vouched: dict[str, Any], upstream: str
) -> Response:
    """Sign in to the org of index `row`. A dashboard signs in at the org's own host, which
    starts its own round trip (the IdP signs the person in again without asking where it
    can); an org with no host of its own signs in on its cell's host. A device or a client's
    sign-in is bound to this host's issuer, so only an org of this cell finishes here."""
    org = row["org"]
    hosted = _hosted(row)
    here = row["cell"] == settings.cell
    if pending["kind"] == "dashboard" and (hosted or not here):
        await oidc.revoke(upstream)
        if hosted:
            return RedirectResponse(f"{org_host.origin(org)}/oauth/sso", status_code=303)
        query = urlencode({"org": org})
        return RedirectResponse(f"{_cell_origin(row['host'])}/oauth/sso?{query}", status_code=303)
    if not here:
        return await _signs_in_elsewhere(pending, row, upstream)
    return await oauth.finish_sign_in({**pending, "org": org}, email, vouched, upstream)


async def _signs_in_elsewhere(
    pending: dict[str, Any], row: dict[str, Any], upstream: str
) -> Response:
    """The page for a device or a client's sign-in whose org is on another cell: its token
    is minted there, so the person signs in at the org's own address."""
    await oidc.revoke(upstream)
    address = html.escape(_org_address(row))
    if pending["kind"] == "device":
        await device.deny(pending["user_code"])
        how = f"<p>Run <b>loom login --url {address}</b> instead.</p>"
    else:
        denied = oauth.back_to_client(
            pending["redirect_uri"],
            {"error": "access_denied"},
            pending["mcp_state"],
            iss=oauth.idp_return_issuer(),
        )
        how = (
            f"<p>Connect your client to <b>{address}/mcp</b> instead.</p>"
            f'<p><a href="{html.escape(denied.headers["location"])}">Back to the client</a></p>'
        )
    return oauth.html_page(
        "Sign in to Loom", f"<h2>Your org signs in at its own address</h2>{how}", 409
    )


def _choose_cookie(ticket: str) -> str:
    """The cookie binding a chooser's ticket to the browser that did the IdP round trip."""
    return f"loom_choose_{token_id(ticket)[:12]}"


async def _offer_choice(
    pending: dict[str, Any],
    email: str,
    vouched: dict[str, Any],
    upstream: str,
    rows: list[dict[str, Any]],
    domain: dict[str, Any] | None,
) -> Response:
    """The chooser of `rows`' orgs, invitations marked, and the org of the email's
    `domain`, or else, on the shared host, a new org of the person's own, while none is
    verified. As the link offer does, the record stays here under a ticket and the browser
    holds only the binding, a few dozen bytes however long the list. A device or a client's
    sign-in lists the orgs of other cells as their addresses."""
    if pending["kind"] == "dashboard":
        await oidc.revoke(upstream)  # the chosen org's host signs in again
        upstream = ""
    if domain is not None and all(r["org"] != domain["org"] for r in rows):
        rows = [*rows, domain]
    on_cell = pending["kind"] == "dashboard"
    choices = [r for r in rows if on_cell or r["cell"] == settings.cell]
    elsewhere = [r for r in rows if r not in choices]
    new = _shared_host() and domain is None and not any(r["verified"] for r in rows)
    ticket, binding = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
    try:
        await oauth.store.save_pending(
            token_id(ticket),
            {
                "kind": "choose",
                "email": email,
                "vouched": vouched,
                "sign_in": pending,
                "orgs": choices,
                "new": new,
                "binding": token_id(binding),
                "upstream_refresh": seal(UPSTREAM_PURPOSE, upstream),
            },
        )
    except claims.Busy:
        await oidc.revoke(upstream)
        return oauth.sign_in_unavailable(oauth.restart_url(pending))
    response = _choice_page(ticket, choices, elsewhere, new=new)
    response.set_cookie(
        _choose_cookie(ticket),
        binding,
        max_age=PENDING_TTL,
        path="/oauth/choose",
        secure=settings.oauth_issuer.startswith("https://"),
        httponly=True,
        samesite="strict",  # posted only from the chooser itself
    )
    return response


def _org_label(row: dict[str, Any]) -> str:
    label = html.escape(row.get("display_name") or row["org"])
    return f"{label} (invitation)" if row["role"] == "invited" else label


def _choice_page(
    ticket: str, choices: list[dict[str, Any]], elsewhere: list[dict[str, Any]], *, new: bool
) -> Response:
    buttons = "".join(
        f'<button type="submit" name="org" value="{html.escape(r["org"])}">{_org_label(r)}</button>'
        for r in choices
    )
    if new:
        buttons += (
            '<button type="submit" name="decision" value="new" class="secondary">'
            "A new org of your own</button>"
        )
    links = "".join(
        f'<li><a href="{html.escape(_org_address(r))}">{_org_label(r)}</a></li>' for r in elsewhere
    )
    others = f"<p>These sign in at their own address:</p><ul>{links}</ul>" if links else ""
    return oauth.html_page(
        "Sign in to Loom",
        f"""<h2>Choose an org</h2>
<form method="post" action="/oauth/choose">
<input type="hidden" name="ticket" value="{ticket}">
{buttons}
</form>{others}""",
    )


@router.post("/oauth/choose")
async def choose_org(request: Request) -> Response:
    """The chooser's answer: the org picked, which must be one it listed, or a new one."""
    f = await oauth.form_body(request)
    ticket = f.get("ticket", "")
    held = await oauth.store.pending(token_id(ticket))
    binding = token_id(request.cookies.get(_choose_cookie(ticket), ""))
    if (
        held is None
        or held.get("kind") != "choose"
        or not secrets.compare_digest(binding, held.get("binding", ""))
    ):
        return oauth.expired_sign_in()
    new = f.get("decision") == "new" and held["new"]
    row = next((r for r in held["orgs"] if r["org"] == f.get("org")), None)
    if row is None and not new:
        return oauth.html_page("Sign in to Loom", "<h2>That org was not offered</h2>", 400)
    if await oauth.store.take_pending(token_id(ticket)) is None:
        return oauth.expired_sign_in()  # the form sent twice: the other one carries on
    upstream = unseal(UPSTREAM_PURPOSE, held["upstream_refresh"])
    sign_in, email, vouched = held["sign_in"], held["email"], held["vouched"]
    try:
        if row is None:
            address = address_key(client_address(request))
            response = await _land_new(address, sign_in, email, vouched, upstream)
        else:
            response = await _land(sign_in, row, email, vouched, upstream)
    except Exception as e:  # noqa: BLE001 — the ticket is spent: the person starts again
        log.warning("oauth: the chosen org's sign-in failed: %r", e)
        await oauth.revoke_at(sign_in, upstream)
        response = oauth.sign_in_unavailable(oauth.restart_url(sign_in))
    response.delete_cookie(_choose_cookie(ticket), path="/oauth/choose")
    return response
