"""Finding one's org from the shared host (docs/architecture/cells.md, "Platform sign-in").
Under `oidc_jit_org_mode=personal` the first cell serves `/org/find`: a form that takes an
email and mails it the sign-in link of each org where the router's email-to-org index lists
an account for it, the accounts no sign-in there verified included, since only the mailbox
owner reads the list.

The answer is one page, the same for every address. The gates count every request before
anything reads the index, and the lookup and the mail run in a task started once the page
is sent, so neither the answer nor its timing says whether the email has an org.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from starlette.background import BackgroundTask

from server.auth import attempts, identity_index, oauth, org_host, platform_signin
from server.auth.attempts import Attempts, address_key, client_address
from server.auth.self_signup import valid_signup_email
from server.core import cell
from server.core.ch import set_query_tag
from server.identity.app import mail
from server.identity.app.org_signup import mailbox_key

log = logging.getLogger(__name__)
router = APIRouter()

FIND_PATH = "/org/find"
_TITLE = "Find your Loom org"
# Counted apart from sign-ups: a lookup makes nothing, so it must not spend their allowance.
_addresses = Attempts("signin.find.address", 20, 3600)
_mails = Attempts("signin.find.mail", 3, 3600)
_FORM = f"""<h2>{_TITLE}</h2>
<p>Enter your email. If it has an account, we email it a sign-in link for each of its
orgs.</p>
<form method="post" action="{FIND_PATH}">
<input type="email" name="email" aria-label="Email" autocomplete="email" maxlength="254"
required>
<button type="submit">Email me my orgs</button>
</form>"""
_SENT = (
    "<h2>Check your email</h2><p>If this email has an account, we sent it a sign-in link "
    "for each of its orgs.</p>"
)


def served() -> bool:
    """Whether this host serves the form: under `personal`, with mail, on the shared host,
    the first cell's, whose index reads cover every org (a later cell's cover its own)."""
    return (
        identity_index.personal()
        and not org_host.current()
        and cell.is_first() is not False
        and mail.can_send()
    )


def _page(body: str, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    return oauth.html_page(_TITLE, body, status, headers)


def _gate() -> None:
    """404 where the form is not served."""
    if not served():
        raise HTTPException(status_code=404)


@router.get(FIND_PATH)
async def find_form() -> Response:
    _gate()
    return _page(_FORM)


@router.post(FIND_PATH)
async def find(request: Request) -> Response:
    """The page every address gets, with the lookup and the mail started after it."""
    set_query_tag("auth.org_find")
    _gate()
    email = (await oauth.form_body(request)).get("email", "").strip()
    if not valid_signup_email(email.lower()):
        error = '<p class="error">Enter a valid email address.</p>'
        return _page(error + _FORM, 400)
    gates = [
        (_addresses, address_key(client_address(request))),
        (_mails, mailbox_key(email)),
    ]
    if not await attempts.allow_all(gates):
        return _page(
            "<h2>Too many requests</h2><p>Too many from here or for this email. "
            "Try again in an hour.</p>",
            429,
            {"Retry-After": "3600"},
        )
    response = _page(_SENT)
    response.background = BackgroundTask(_mail_orgs, email)
    return response


async def _mail_orgs(email: str) -> None:
    """Mail `email` the sign-in link of each org where the index lists an account of it,
    and nothing when there is none. A failure is only logged, as the page is sent."""
    try:
        rows = (await identity_index.lookup(email)).orgs
    except Exception as e:  # noqa: BLE001 — the answer is sent; the person asks again
        log.warning("org find: the email-to-org index did not answer: %s", _named(e))
        return
    # No invitations: an org's admin can invite any address, and this mail, sent from the
    # operator's address, would carry that org's name and a link to its own sign-in. The
    # shared host's chooser lists them once the deployment's IdP has verified the email.
    accounts = [r for r in rows if r["role"] != "invited"]
    if accounts:
        await mail.send_org_list(
            email, [(r["org"], platform_signin.sign_in_link(r)) for r in accounts]
        )


def _named(e: Exception) -> str:
    """An error as a log line names it: its code, never the address it was about."""
    return str(getattr(e, "code", "") or type(e).__name__)


def attach(app: Any) -> None:
    app.include_router(router)
