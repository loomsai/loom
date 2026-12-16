"""The person behind a credential, and whether a namespace is the caller's own.

Both follow the reader rule of `server.auth.reader_identity` (docs/architecture/security.md,
"Mirrored reader identity"): only a sign-in session, a personal token (its signed
`reads_as_creator` claim) or a root token that acts for nobody else is a person. A general
service-account token (a Standard or capture dashboard token, `loom mint-token` without
`--user-token`), an admin-minted token and every child token name nobody: each is its own
writer, even in its creator's personal namespace. Reading as the bare `creator` claim instead
would give an admin's shared CI token, or a narrow token a person hands to a tool, the
creator's private sessions.

`server.auth` may not read a domain's tables, so `caller_owns` takes the namespace's
`owner_email` from its caller; `server.identity.app.namespace.namespace_is_own` is the entry
point for a caller that holds only the name.
"""

from __future__ import annotations

from server.auth.jwt import AuthInfo
from server.auth.personal_namespace import is_own_namespace
from server.auth.reader_identity import reader_subject
from server.auth.service_accounts import RegistryUnreadable, read_sa_creator
from server.settings import settings


def person_behind(auth: AuthInfo | None) -> str:
    """The person a credential acts as: a sign-in's subject or a personal token's creator
    (`reader_subject`); else, for a root token that is not a service account and acts for
    nobody else (no `creator`, impersonation, agent or end-user identity: `loom mint-token
    --subject ana@... --user-token`), its own subject; else ''."""
    if auth is None:
        return ""
    person = reader_subject(auth)
    if person:
        return person
    acts_for_someone = (
        auth.is_service_account
        or auth.creator
        or auth.impersonated_by
        or auth.agent_principal
        or auth.read_user_id
    )
    return "" if acts_for_someone else str(auth.subject or "")


async def caller_owns(org: str, namespace: str, owner_email: str, auth: AuthInfo | None) -> bool:
    """Whether `namespace` is the caller's own:

    - on a server without sign-in, every namespace is the one user's;
    - the person behind the credential is the namespace's `owner_email` (in any case), and
      the namespace is a personal one (`is_own_namespace`) or is named after its owner
      (self sign-up and SSO accounts, a claimed agent sign-up);
    - the caller is the agent service account of an agent sign-up namespace, which the
      namespace itself created and owns.

    A registry that cannot be read is not own: own is a privilege, so it fails closed."""
    if not settings.auth_actually_required():
        return True
    owner = owner_email.strip()
    if auth is None or not auth.subject or not owner:
        return False
    person = person_behind(auth)
    if person:
        return _person_owns(person, namespace, owner)
    # A delegated or on-behalf token is nobody's own, and an agent sign-up's account owns
    # only the namespace named after it: the registry is read for that one namespace.
    if not auth.is_service_account or auth.creator or namespace != owner:
        return False
    try:
        creator = await read_sa_creator(org, auth.subject)
    except RegistryUnreadable:
        return False
    return creator is not None and creator.kind == "agent" and creator.subject == namespace


async def creator_owns(org: str, namespace: str, owner_email: str, auth: AuthInfo | None) -> bool:
    """Whether the person this token was made by, or the person a default `loom mint-token
    --subject <person>` service-account token names, owns `namespace` although the token is
    not that person. It words the notice that tells such a token to become a "My coding
    agent" token, and grants nothing. False with sign-in off, for a person (`caller_owns`
    decides), for an agent sign-up's account and when the registry cannot be read."""
    owner = owner_email.strip()
    if (
        not settings.auth_actually_required()
        or auth is None
        or not auth.subject
        or not owner
        or person_behind(auth)
    ):
        return False
    holder = ""
    if auth.subject.startswith("sa:"):
        try:
            creator = await read_sa_creator(org, auth.subject)
        except RegistryUnreadable:
            return False
        if creator is not None and creator.kind != "agent":
            holder = creator.subject
    elif auth.is_service_account:
        holder = auth.subject
    return bool(holder) and _person_owns(holder, namespace, owner)


def _person_owns(person: str, namespace: str, owner: str) -> bool:
    """`person` owns `namespace`: it is the owner, and the namespace is a personal one or is
    named after its owner."""
    return person.casefold() == owner.casefold() and (
        is_own_namespace(namespace) or owner == namespace
    )
