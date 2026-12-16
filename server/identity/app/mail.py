"""The emails Loom sends over SMTP when `smtp_url`, `mail_from` and `public_base_url` are
set: `grants.invite`'s invitation link and its notice to a person granted at once,
`namespace.join`'s email telling a namespace's admins of a new request, the link that
verifies a self-service org sign-up, and the list of a person's orgs that `/org/find` sends.
A failed send is logged and reported as not sent: the invitation stands, and whoever made
it copies the link instead, the grant stands untold, or the request waits in the
dashboard."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from urllib.parse import unquote, urlsplit

import idna

from server.core.naming import validate_namespace_name
from server.settings import settings

log = logging.getLogger(__name__)


def link_base() -> str:
    """The configured URL every emailed link starts with; "" when the setting names none."""
    return settings.public_base_url.strip().rstrip("/")


def can_send() -> bool:
    # On the link's own base, so a setting that names no URL ("/") sends no mail with no link.
    return bool(settings.smtp_url and settings.mail_from and link_base())


def _addressed(to: str, subject: str) -> EmailMessage:
    """A message to `to` under `subject`, with the headers every message carries."""
    msg = EmailMessage()
    msg["From"] = settings.mail_from
    # The domain in IDNA's ASCII form, so a relay without SMTPUTF8 takes the address; only
    # a non-ASCII local part still needs it. UTS 46 maps it to lower case first, which a
    # non-ASCII label typed with a capital letter needs.
    local, _, domain = to.rpartition("@")
    msg["To"] = f"{local}@{idna.encode(domain, uts46=True).decode('ascii')}"
    msg["Subject"] = subject
    # Required of every message (RFC 5322); a relay passes a client's message on as sent.
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(domain=parseaddr(settings.mail_from)[1].rpartition("@")[2])
    return msg


def _headers(to: str, *, lead: str, namespace: str) -> tuple[EmailMessage, str]:
    """The message's headers, and how its text names the namespace."""
    # The email goes out as the operator's address, and any viewer can register a namespace
    # under free text, so it names one only in the shape the server gives names.
    try:
        named = validate_namespace_name(namespace) == namespace
    except ValueError:
        named = False
    msg = _addressed(to, f"{lead} to {namespace if named else 'a namespace'} on Loom")
    return msg, f"the Loom namespace {namespace}" if named else "a Loom namespace"


def _message(
    to: str, *, inviter: str, namespace: str, role: str, url: str, expires_at: int
) -> EmailMessage:
    until = datetime.fromtimestamp(expires_at, UTC).strftime("%d %B %Y, %H:%M UTC")
    lead = f"{inviter} invited you" if inviter else "You are invited"
    msg, where = _headers(to, lead=lead, namespace=namespace)
    msg.set_content(
        f"{lead} to {where}, with the role {role}.\n\n"
        f"Open this link, sign in, and accept:\n{url}\n\n"
        f"The link works once, until {until}. If you did not expect it, ignore this email.\n"
    )
    return msg


def _notice(to: str, *, inviter: str, namespace: str, role: str, url: str) -> EmailMessage:
    lead = f"{inviter} added you" if inviter else "You were added"
    msg, where = _headers(to, lead=lead, namespace=namespace)
    msg.set_content(f"{lead} to {where}, with the role {role}.\n\nOpen it:\n{url}\n")
    return msg


def _request(to: str, *, requester: str, namespace: str, role: str, url: str) -> EmailMessage:
    lead = f"{requester} asks for access" if requester else "Someone asks for access"
    msg, where = _headers(to, lead=lead, namespace=namespace)
    msg.set_content(
        f"{lead} to {where}, with the role {role}.\n\n"
        f"You can approve or decline it in Loom:\n{url}\n"
    )
    return msg


def _org_signup(to: str, *, org: str, url: str) -> EmailMessage:
    # The caller checked `org` against the org name rule: a DNS label.
    msg = _addressed(to, f"Confirm the Loom org {org}")
    msg.set_content(
        f"Someone signed up for the Loom org {org} with this address.\n\n"
        f"To create it, open this link and confirm:\n{url}\n\n"
        "The link works for 24 hours. If you did not sign up, ignore this email.\n"
    )
    return msg


def _org_list(to: str, orgs: list[tuple[str, str]]) -> EmailMessage:
    # Org names and links only: a display name is text an org's admin chose, and this
    # mail goes out from the operator's address.
    msg = _addressed(to, "Your Loom orgs")
    listed = "".join(f"{org}: {url}\n" for org, url in orgs)
    msg.set_content(
        "Someone asked which Loom orgs this address has an account in. Sign in to each at "
        f"its link:\n\n{listed}\n"
        "If you did not ask, ignore this email.\n"
    )
    return msg


def _send(msg: EmailMessage) -> None:
    u = urlsplit(settings.smtp_url)
    host = u.hostname or ""
    tls = ssl.create_default_context()
    client: smtplib.SMTP
    if u.scheme == "smtps":
        client = smtplib.SMTP_SSL(
            host, u.port or 465, context=tls, timeout=settings.smtp_timeout_seconds
        )
    else:  # smtp://, the only other scheme the setting takes
        client = smtplib.SMTP(host, u.port or 587, timeout=settings.smtp_timeout_seconds)
    with client:
        if u.scheme == "smtp":
            client.ehlo()
            # The link admits whoever reads it, and a login's password goes with it: neither
            # is sent in the clear.
            if not client.has_extn("starttls"):
                raise smtplib.SMTPNotSupportedError("the server offers no STARTTLS")
            client.starttls(context=tls)
            client.ehlo()
        if u.username:
            client.login(unquote(u.username), unquote(u.password or ""))
        client.send_message(msg)


# Sends run on threads of their own: one past the timeout keeps its thread until each socket
# step times out, so a stalled relay holds these, not the threads every other
# `asyncio.to_thread` caller (name resolution among them) shares.
THREADS = 4  # not a setting: a bound on blocked threads; the mail limits bound the rate
_EXECUTOR = ThreadPoolExecutor(max_workers=THREADS, thread_name_prefix="loom-mail")


async def send_invite(
    to: str, *, inviter: str, namespace: str, role: str, url: str, expires_at: int
) -> bool:
    """Email the link to `to`, which the caller has checked may be mailed; True when the
    mail server took it."""
    return await _deliver(
        lambda: _message(
            to, inviter=inviter, namespace=namespace, role=role, url=url, expires_at=expires_at
        )
    )


async def send_notice(to: str, *, inviter: str, namespace: str, role: str, url: str) -> bool:
    """Tell `to`, granted at once and checked by the caller as mailable, where the role is;
    True when the mail server took it."""
    return await _deliver(
        lambda: _notice(to, inviter=inviter, namespace=namespace, role=role, url=url)
    )


async def send_request(to: str, *, requester: str, namespace: str, role: str, url: str) -> bool:
    """Tell `to`, an admin of `namespace` checked by the caller as mailable, that
    `requester` asks for `role` there; True when the mail server took it."""
    return await _deliver(
        lambda: _request(to, requester=requester, namespace=namespace, role=role, url=url)
    )


async def send_org_signup(to: str, *, org: str, url: str) -> bool:
    """Mail `to` the link that verifies its sign-up for `org`; True when the mail server
    took it."""
    return await _deliver(lambda: _org_signup(to, org=org, url=url))


async def send_org_list(to: str, orgs: list[tuple[str, str]]) -> bool:
    """Mail `to` the sign-in link of each of its orgs, as (org, link) pairs; True when the
    mail server took it."""
    return await _deliver(lambda: _org_list(to, orgs))


async def _deliver(build: Callable[[], EmailMessage]) -> bool:
    try:
        # Inside: the email library refuses a header with a line break in it.
        msg = build()
        # The whole exchange, not each step: the op answers only after it. A send past it
        # may still arrive.
        sent = asyncio.get_running_loop().run_in_executor(_EXECUTOR, _send, msg)
        await asyncio.wait_for(sent, settings.smtp_timeout_seconds)
    except Exception as e:  # noqa: BLE001 — a failed email must not fail the op that sends it
        # Not the address: the audit row leaves it out, and no erasure reaches the log.
        log.warning("mail: not sent: %s", type(e).__name__)
        return False
    return True
