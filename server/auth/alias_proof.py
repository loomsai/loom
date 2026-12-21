"""The proof of a pending alias (`server.auth.alias_rows`): the person signs in with the
address at the identity provider, in a round trip of its own kind, `alias_confirm`, which
signs nobody in. Loom tokens carry no email, so only the provider can vouch for the address.

1. The person presses Confirm in the dashboard (Settings, Connected accounts, Your email
   aliases), which calls `person.alias_confirm` from their own sign-in session and gets a
   ticket sealed for 120 s (`ticket`).
2. The dashboard posts the ticket to `POST /oauth/alias-confirm` as a top-level form
   navigation; the server refuses a post from another site, and a `GET` is 405, so no link
   starts a proof. The route starts the round trip with `prompt=login`, so the provider asks
   for credentials rather than answering for the session the browser holds; the pending
   sign-in lives only in the cookie that redirect sets in the posting browser, and no URL
   carries the address. On an org host with no connection of its own the round trip is the
   platform hand-off (`platform_signin.start_hand_off`), which asks with `prompt=login` too.
3. The callback hands the kind to `finish_oidc` right after it reads the verified email,
   before any account step: no account is resolved, linked, provisioned or attested, and no
   token is minted. The alias is verified when the email is its address and the claim check
   passes (`alias_rows.prove`); otherwise it stays pending.
"""

from __future__ import annotations

import html
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from server.auth import alias_rows, oauth, org_host
from server.auth.attempts import client_address
from server.auth.jwt import AuthInfo
from server.auth.sessions import is_primary_session
from server.core.errors import GrantBusyError, PreconditionFailedError
from server.core.secrets_at_rest import open_sealed, seal
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)

router = APIRouter()

KIND = "alias_confirm"
PATH = "/oauth/alias-confirm"
# Where the person's own aliases are listed, and where every proof page leads back to.
PLACE = "/settings/connected-accounts"
_PURPOSE = "alias-confirm"
TICKET_TTL_S = 120  # not a setting: the dashboard posts the ticket the moment it gets it
_TITLE = "Confirm an email alias"


def person_of(auth: AuthInfo | None) -> str:
    """The subject of a person's own primary sign-in session (`is_primary_session`), else
    ''."""
    return auth.subject if auth is not None and is_primary_session(auth) else ""


def ticket(org: str, person: str, alias_id: str) -> str:
    """The sealed start of a proof of `person`'s alias `alias_id`, valid `TICKET_TTL_S`."""
    record = {"org": org, "person": person, "alias_id": alias_id}
    return seal(_PURPOSE, json.dumps({**record, "exp": int(time.time()) + TICKET_TTL_S}))


def _opened(sealed: str) -> dict[str, str] | None:
    """The proof a ticket starts, or None for one expired or not sealed here."""
    raw = open_sealed(_PURPOSE, sealed)
    record: dict[str, Any] | None = json.loads(raw) if raw else None
    if record is None or int(record.get("exp", 0)) < int(time.time()):
        return None
    return {k: str(record[k]) for k in ("org", "person", "alias_id")}


def _page(heading: str, text: str, status: int = 200) -> Response:
    return oauth.html_page(
        _TITLE,
        f"<h2>{html.escape(heading)}</h2><p>{html.escape(text)}</p>"
        f'<p><a href="{PLACE}">Back to your connected accounts</a></p>',
        status,
    )


def _expired() -> Response:
    return _page("This confirmation has expired", "Press Confirm again.", 400)


async def _pending(proof: dict[str, str]) -> alias_rows.AliasRow | None:
    """The alias the proof names, while it is still pending for its person."""
    rows = await alias_rows.own(proof["org"], [proof["person"]])
    return next(
        (r for r in rows if r.alias_id == proof["alias_id"] and r.state == alias_rows.PENDING),
        None,
    )


@router.post(PATH)
async def alias_confirm(request: Request) -> Response:
    """Start the proof a posted ticket names: an identity provider round trip of kind
    `alias_confirm` that asks the person to sign in with the address. Writes nothing."""
    form = await oauth.form_body(request)
    proof = _opened(form.get("ticket", ""))
    if proof is None or org_host.current() not in ("", proof["org"]):
        return _expired()
    if await _pending(proof) is None:
        return _expired()
    connection = await oauth.host_connection()
    if connection is None and settings.oauth_login_provider != "oidc":
        return _page(
            "This server has no identity provider",
            "An alias is confirmed by signing in with it at your identity provider.",
            404,
        )
    return await oauth.start_oidc_login(
        KIND, client_address(request), connection=connection, prompt="login", **proof
    )


async def finish_oidc(pending: dict[str, Any], email: str, upstream: str) -> Response:
    """The identity provider vouched for `email` in a proof `alias_confirm` started: verify
    the alias when `email` is its address and the claim check passes, else leave it pending.
    The provider's refresh token is not kept. Signs nobody in."""
    await oauth.revoke_at(pending, upstream)
    org, person, wanted = pending["org"], pending["person"], pending["alias_id"]
    try:
        row = await alias_rows.prove(org, person, wanted, email)
    except GrantBusyError:
        return _page(
            "Not confirmed yet",
            "Loom could not confirm this alias right now. Press Confirm again in a minute.",
            503,
        )
    except PreconditionFailedError as e:
        # Only `alias_taken`: the pending row already counts the address as the person's.
        log.info("alias proof in %r refused: %s", org, e.extra.get("reason"))
        return _page(
            "This alias cannot be confirmed",
            "The address belongs to another account here. Ask an org admin to remove it from "
            "the other account first.",
            409,
        )
    if row is None:
        return _page(
            "This alias was not confirmed",
            "Sign in with the alias's own address, as its own account, to confirm it. The "
            "alias stays waiting until then.",
            403,
        )
    await audit.emit(
        "auth.alias_verified",
        org=org,
        namespace="-",
        actor=person,
        subject={"alias_id": row.alias_id, "origin": row.origin},
    )
    return _page(
        "Alias confirmed",
        "Loom now reads this address as yours, wherever a list or a grant names it.",
    )
