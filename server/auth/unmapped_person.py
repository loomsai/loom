"""The upstream user a trusted caller answers, when that user has no Loom account.

A service in front of Loom (a chat app) can answer someone who signed in only upstream:
no Loom subject to act for, so no `X-Loom-On-Behalf-Of`. Calling as itself, it names that
person with `X-Loom-Unmapped-Person: <upstream id>`, and the call's read receipts record
`person = 'unmapped:<id>'`. A call that names no user is the person's too: its ledger row
files that `user_id` (`server.transport._common.ledger_identity`), which its spans, its
model calls and its receipts' `user_id` then carry. The person's reads are on the record
and a user erasure of `unmapped:<id>` finds them. Only a trusted caller acting as itself
(`trusted_callers`, no `X-Loom-On-Behalf-Of`) is honoured: from any other caller the
header changes nothing and the answer names it in `ignored_args`. The header grants
nothing: the call keeps the caller's own reach.

The HTTP op route binds it once per request (`bind`), before the body is read; MCP does
not read it.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from typing import TYPE_CHECKING

from server.core.principals import UNMAPPED

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

HEADER = "X-Loom-Unmapped-Person"
# An upstream user id as the header carries it: a member id, a login or an email.
_SHAPE = re.compile(r"[A-Za-z0-9._:@-]{1,256}")  # not a setting: the bound of an upstream id

# What a malformed value from a trusted caller is answered with (422).
MALFORMED = (
    f"{HEADER} names an upstream user id: 1 to 256 characters of letters, digits and . _ : @ -"
)

_named: ContextVar[str] = ContextVar("loom_unmapped_person", default="")
_ignored: ContextVar[bool] = ContextVar("loom_unmapped_person_ignored", default=False)


def acting_as_itself(auth: AuthInfo | None) -> bool:
    """Whether the request runs as a trusted caller on its own behalf: its subject is in
    `trusted_callers` and it acts for nobody (no `impersonated_by` once `effective_auth`
    ran)."""
    from server.settings import settings

    return (
        auth is not None
        and not auth.impersonated_by
        and auth.subject in settings.trusted_callers_set
    )


def bind(auth: AuthInfo | None, raw: str | None) -> None:
    """Set the request's unmapped person from the header's value, or mark the header
    ignored when the caller may not send it. Sets both variables on every call, so a
    request never reads another's. ValueError for a value a trusted caller sent that is
    not 1 to 256 characters of `[A-Za-z0-9._:@-]`."""
    value = (raw or "").strip()
    honoured = bool(value) and acting_as_itself(auth)
    if honoured and not _SHAPE.fullmatch(value):
        _named.set("")
        _ignored.set(False)
        raise ValueError(MALFORMED)
    _named.set(UNMAPPED + value if honoured else "")
    _ignored.set(bool(value) and not honoured)


def person() -> str:
    """`unmapped:<id>` for the request's honoured header, '' otherwise."""
    return _named.get()


def ignored() -> list[str]:
    """`[HEADER]` when the request sent the header and it was not honoured, else []."""
    return [HEADER] if _ignored.get() else []
