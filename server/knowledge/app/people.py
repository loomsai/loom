"""The person a request's token stands for, folded onto one spelling per person.

Knowledge gaps count askers and knowledge reports name reporters this way, so one
person's tokens count once and a user erasure finds their rows by their spellings.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

# Service accounts a creator chain may climb before it is treated as unresolved.
_MAX_CREATOR_HOPS = 8  # not a setting: a bound on a registry walk, not a deployment's capacity


def token_person() -> tuple[str, str]:
    """(person, end user): the person the token stands for. The end user of an end-user
    token; else the token's `creator` claim, the person at the root of a delegated token
    or service account, so the tokens a person mints for themselves count once; else the
    token's subject. ('', '') without a token."""
    from server.auth.context import current_auth
    from server.core.principals import USER, principal_id

    auth = current_auth()
    if auth is None:
        return "", ""
    end_user = principal_id(auth.subject, USER)
    if end_user:
        return end_user, end_user
    root = auth.creator or auth.subject
    return root or "", ""


class PersonUnresolved(Exception):
    """The directory could not be read, or ties the subject to two accounts."""

    def __init__(self, message: str, *, tied: bool = False) -> None:
        super().__init__(message)
        self.tied = tied


async def one_person(org: str, subject: str) -> str:
    """`subject` folded onto one spelling per person: a service account's creator, and a
    human's spelling as the directory ties it (the login handle for a contact email), so
    one person's two spellings count once and a user erasure finds them. '' when either
    cannot be read."""
    try:
        return await folded_person(org, subject)
    except PersonUnresolved:
        return ""


async def folded_person(org: str, subject: str) -> str:
    """`one_person`, raising `PersonUnresolved` where the service-account registry or the
    directory fails, or the directory ties the subject to two accounts. '' only when no
    person stands behind the subject."""
    from server.auth.aliases import login_handle

    subject = await _registered_creator(org, subject)
    if not subject:
        return ""
    try:
        folded = await login_handle(org, subject)
    except Exception as e:
        log.warning("token person not resolved: %s", type(e).__name__)
        raise PersonUnresolved("the directory could not be read") from e
    if folded is None:
        raise PersonUnresolved("the directory ties the token to two accounts", tied=True)
    return folded


async def _registered_creator(org: str, subject: str) -> str:
    """The person behind a service account, for a token minted without the `creator`
    claim: the first subject in its creator chain that is not a service account, as the
    registry records it; any other subject as given. '' when the chain has no person in it
    or is longer than `_MAX_CREATOR_HOPS`: an unknown principal is never counted as a
    separate person. A registry that cannot be read raises `PersonUnresolved`, since the
    same token names its person once the registry answers."""
    from server.auth.service_accounts import RegistryUnreadable, read_sa_creator

    for _ in range(_MAX_CREATOR_HOPS):
        if not subject.startswith("sa:"):
            return subject
        try:
            creator = await read_sa_creator(org, subject)
        except RegistryUnreadable as e:
            raise PersonUnresolved("the service-account registry could not be read") from e
        if creator is None or not creator.subject:
            return ""
        if creator.kind == "agent":
            # An agent sign-up: the namespace made its own account, and no person stands
            # behind it.
            return ""
        subject = creator.subject
    return ""
