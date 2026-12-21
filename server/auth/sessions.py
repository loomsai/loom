"""A person's own primary sign-in session: the one credential an act only the person may
take accepts (connecting an account, proving an email alias)."""

from __future__ import annotations

from server.auth.jwt import AuthInfo
from server.settings import settings


def is_primary_session(auth: AuthInfo | None) -> bool:
    """Whether `auth` is a person's own first-party sign-in session, issued at a known time
    in one org: no bot, service token, token a person minted, delegated or acting-for call,
    nor a server without sign-in, where nobody is a person."""
    return not (
        auth is None
        or not settings.auth_actually_required()
        or not auth.session_id
        or not auth.first_party
        or auth.is_service_account
        or auth.impersonated_by
        or auth.creator
        or auth.parents
        or auth.agent_principal
        or auth.read_user_id
        or auth.reads_as_creator
        or auth.issued_at is None
        or auth.org in ("", "*")
    )
