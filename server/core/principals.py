"""The grant subjects of collections besides Loom's own accounts
(server/auth/gateway.py): an end user `user:<id>`, a group `group:<id>`, an
agent `agent:<id>`, and `everyone`, which every request acting in the org
holds. An id is lowercase: each principal has exactly one spelling."""

from __future__ import annotations

import hashlib
import re

from server.core.naming import SENTINEL

USER, GROUP, AGENT = "user:", "group:", "agent:"
PRINCIPAL_PREFIXES = (USER, GROUP, AGENT)
EVERYONE = "everyone"
SERVICE_ACCOUNT = "sa:"
# How a receipt or a ledger row names an upstream user a trusted caller reported as no Loom
# user (`X-Loom-Unmapped-Person`): never a Loom user id, so no token subject spells it.
UNMAPPED = "unmapped:"
# What no Loom token's subject starts with (`is_reserved_subject`).
RESERVED_PREFIXES = (*PRINCIPAL_PREFIXES, UNMAPPED)
# Subjects with one spelling: service accounts and these principals.
ONE_SPELLING = (SERVICE_ACCOUNT, *PRINCIPAL_PREFIXES)
# The form of a principal id, for the readers that match it in a statement too.
ID_PATTERN = r"[a-z0-9][a-z0-9._@-]{0,127}"
_ID = re.compile(ID_PATTERN)


def is_principal_id(ident: str) -> bool:
    """Whether `ident` is a well-formed principal id (lowercase, as `_ID`)."""
    return _ID.fullmatch(ident) is not None


def principal_id(value: str, prefix: str) -> str:
    """The id of `value` when it is `prefix<id>` with a well-formed id, else ''."""
    if not value.startswith(prefix):
        return ""
    ident = value[len(prefix) :]
    return ident if is_principal_id(ident) else ""


# Why a Loom token refuses a subject `is_reserved_subject` holds.
RESERVED_SUBJECT = (
    "a token subject may not be a grant principal (user:, group:, agent:, everyone) "
    "or an unmapped person (unmapped:), nor end in one after a '/'"
)
# Why a Loom token refuses a subject that is empty or blank, or that starts or ends with
# whitespace: the subject is who a row's `actor` and a subject revocation name, and a
# name holds a character and has no whitespace around it.
BLANK_SUBJECT = "a token subject may not be empty or blank, nor start or end with whitespace"
# Why a Loom token refuses a subject that holds a NUL: revocation keys an operator's
# cutoffs by a NUL a subject never has.
NUL_SUBJECT = "a token subject may not contain a NUL character"
# Why a Loom token refuses the subject `-`: a row and the run ledger hold it where no
# caller is known, so a caller under it would be read as none.
SENTINEL_SUBJECT = f"a token subject may not be {SENTINEL!r}, which stands for no caller"


def has_aliases(subject: str) -> bool:
    """Whether `subject` may be a person's spelling the directory ties to others:
    not empty, `*`, a one-spelling principal (`ONE_SPELLING`) or `everyone`."""
    return subject not in ("", "*", EVERYONE) and not subject.startswith(ONE_SPELLING)


def is_reserved_subject(subject: str) -> bool:
    """True for anything spelled like a grant principal or an unmapped person, in any
    case, or ending in one after a `/` (an end user's revocation key, `<org>/user:<id>`):
    only an end-user issuer's token may produce a grant principal's (not a Loom token, not
    a trusted caller), and `everyone` and `unmapped:` none at all, so the erasure
    statements read an `unmapped:` value as no Loom user id."""
    lowered = subject.lower().rpartition("/")[2]
    return lowered.startswith(RESERVED_PREFIXES) or lowered == EVERYONE


def subject_refusal(subject: str) -> str | None:
    """Why no Loom token carries `subject` and no trusted caller acts for it, or None:
    the one rule of the mint, of verification and of `X-Loom-On-Behalf-Of`. Every other
    string is a subject as given: any case, whitespace inside the name, any length."""
    if not subject or subject != subject.strip():
        return BLANK_SUBJECT
    if "\x00" in subject:
        return NUL_SUBJECT
    if is_reserved_subject(subject):  # only an end-user issuer's tokens carry these
        return RESERVED_SUBJECT
    if subject == SENTINEL:
        return SENTINEL_SUBJECT
    return None


# Why an account's address is never a string `has_aliases` holds no person spells: the
# directory would tie the account's owner to a subject that has one spelling.
ONE_SPELLING_ADDRESS = (
    "an account's address may not be a subject with one spelling (a service account's, sa:)"
)


def account_address_refusal(address: str) -> str | None:
    """Why `address` is no address of an account, or None. An account's address is a
    spelling of its owner, so never a string no token subject may spell
    (`subject_refusal`), nor one that is no person's spelling in any case
    (`has_aliases`: a service account's subject, `sa:`). The rule of the link, of an
    identity provider's address and of the readers that tie a stored address."""
    if refusal := subject_refusal(address):
        return refusal
    return None if has_aliases(address.lower()) else ONE_SPELLING_ADDRESS


def is_principal(subject: str) -> bool:
    """True for `everyone`, and a `user:`, `group:` or `agent:` subject with a
    well-formed id."""
    return subject == EVERYONE or any(principal_id(subject, p) for p in PRINCIPAL_PREFIXES)


# A collection's name starts with this (server/auth/sharing.py).
COLLECTION_PREFIX = "col-"
# A user's personal collection: named from the org and the user, so its name
# says whose it is.
PERSONAL_PREFIX = "col-me-"


def personal_name(org: str, subject: str) -> str:
    """The personal collection of the end user `subject` in `org`."""
    return PERSONAL_PREFIX + hashlib.sha256(f"{org}\0{subject}".encode()).hexdigest()[:24]


def end_user_revocation_subject(org: str, subject: str) -> str:
    """The subject an end user's tokens are revoked by: `<org>/user:<id>`. A
    user id holds no `/`, so the last `/` ends the org: no other org's user
    spells the same key."""
    return f"{org}/{subject}"


def org_of_end_user_revocation(subject: str) -> str:
    """The org of `subject` when it is `end_user_revocation_subject(org,
    user:<id>)` exactly as a token's check builds it (a lowercase id), else ''."""
    org, _, user = subject.rpartition("/")
    return org if org and principal_id(user, USER) else ""


def revocation_refusal(subject: str) -> str | None:
    """Why revoking `subject` would end no token, or None."""
    if not subject.strip():
        return "a subject is required"
    if "\x00" in subject:  # the prefixed keys are an operator cutoff's and SCIM's
        return "a subject may not contain a NUL character"
    stripped = subject.strip()  # as `subject_revocation.record` keys it
    if is_reserved_subject(stripped) and not org_of_end_user_revocation(stripped):
        # No token's sub is a bare principal, and an end user's key is built from
        # a lowercase id under a named org: any other spelling cuts off no one.
        return (
            "no token is revoked by that subject; revoke an end user as "
            "<org>/user:<id>, the id as its issuer signs it (lowercase)"
        )
    return None
