"""Shared namespace-name validation, and `named()`: how an identity filter reads
the "-" sentinel the SDKs stamp.

One rule set for every place that accepts a namespace name — the
`LOOM_DEFAULT_NAMESPACE` setting, `namespace.register`, and the SPA's
create dialog — so they cannot drift apart.

The shape: 1–128 chars of lowercase `[a-z0-9-]`, starting with a letter
or digit (a trailing hyphen is legal). Callers with *extra* rules (e.g.
the settings validator reserving `personal-*` for per-subject
auto-provisioning) layer them on top. Two forms are kept for one writer here:
single sign-on's `u-…` names and a mirror's `acl-` and 24 hex digits.
"""

from __future__ import annotations

import re
import secrets
from typing import Any

NAMESPACE_MAX_LEN = 128

# The value of an absent optional identity field (user_id, session_id, run_id)
# on the wire and in every row.
SENTINEL = "-"
# The values that name no user, session or run. The spend rollup's view
# (170_agent_spend_hourly.sql) lists the same two, so a ledger row it counts
# for no user is one `named` reads as no user.
ANONYMOUS_IDS = ("", SENTINEL)
# Namespaces single sign-on creates on a first sign-in (`u-<name>-<hash>`).
# Their names follow from the email, so where it creates them nobody else
# may: it would be waiting, with its creator's grants, for that person's
# first sign-in.
SSO_NAMESPACE_PREFIX = "u-"


# The names JIT tries (server/auth/jit.py): `u-`, the email's local part (up
# to 40), 8 hex of its hash, then maybe `-2` to `-6` or 8 more random hex.
_SSO_NAMESPACE_RE = re.compile(
    rf"{SSO_NAMESPACE_PREFIX}.{{1,40}}-[0-9a-f]{{8}}(-[2-6]|-[0-9a-f]{{8}})?"
)


def is_sso_namespace_name(namespace: str) -> bool:
    """Whether `namespace` has the form of a name JIT gives a person."""
    return bool(_SSO_NAMESPACE_RE.fullmatch(namespace))


def reserved_for_sso(namespace: str) -> bool:
    """Whether a new namespace by this name is single sign-on's to create."""
    from server.settings import settings

    return settings.oidc_jit_provision and is_sso_namespace_name(namespace)


# A namespace's mirror: where its mirrored sources' documents live, each shown only to
# a reader its store's permission list admits (docs/architecture/document-sources.md).
# No token is admitted to a name of this form, and no org-wide scope reaches one.
_MIRROR_FORM = "acl-[0-9a-f]{24}"
_MIRROR_NAME = re.compile(_MIRROR_FORM)
MIRROR_REFUSED = "names of the form acl-<24 hex> are reserved for mirrors"


def new_mirror_name() -> str:
    """A fresh mirror name, of the form `is_mirror_name` reads."""
    return "acl-" + secrets.token_hex(12)


def is_mirror_name(namespace: str) -> bool:
    """Whether `namespace` has a mirror's name, which the gate admits no token to."""
    return _MIRROR_NAME.fullmatch(namespace) is not None


def mirror_name_sql(column: str = "namespace") -> str:
    """`is_mirror_name` over `column`, as a ClickHouse term."""
    return f"match({column}, '^{_MIRROR_FORM}$')"


# A code store holds the chunks that several branches of one repository share
# (docs/architecture/code-index-architecture.md). Like a mirror it is internal: no token is
# admitted to a name of this form and no org-wide scope reaches one. Both forms are
# refused at the same places, and they are read through the helpers below, so a reader
# that must leave out what no caller may name calls one function. (Not to be confused with
# `reserved_for_sso`, which keeps a different prefix for the accounts single sign-on makes.)
_STORE_FORM = "crs-[0-9a-f]{24}"
_STORE_NAME = re.compile(_STORE_FORM)
_RESERVED_FORM = "(acl|crs)-[0-9a-f]{24}"
_RESERVED_NAME = re.compile(_RESERVED_FORM)
STORE_REFUSED = "names of the form crs-<24 hex> are reserved for code stores"
RESERVED_REFUSED = (
    "names of the form acl-<24 hex> and crs-<24 hex> are reserved for mirrors and code stores"
)


def is_store_name(namespace: str) -> bool:
    """Whether `namespace` has a code store's name."""
    return _STORE_NAME.fullmatch(namespace) is not None


def store_name_sql(column: str = "namespace") -> str:
    """`is_store_name` over `column`, as a ClickHouse term."""
    return f"match({column}, '^{_STORE_FORM}$')"


def is_reserved_name(namespace: str) -> bool:
    """Whether `namespace` has a mirror's or a code store's name: a name the gate admits no
    token to, and no org-wide read or export shows."""
    return _RESERVED_NAME.fullmatch(namespace) is not None


def reserved_name_sql(column: str = "namespace") -> str:
    """`is_reserved_name` over `column`, as a ClickHouse term."""
    return f"match({column}, '^{_RESERVED_FORM}$')"


def not_reserved_sql(column: str = "namespace") -> str:
    """A WHERE term that leaves mirrors and code stores out of a read over `column`."""
    return f"NOT {reserved_name_sql(column)}"


# `not_reserved_sql` over `namespace`, in Postgres's regex operator.
NOT_RESERVED_PG = f"namespace !~ '^{_RESERVED_FORM}$'"


def named(value: str | None, *, wildcard: bool = False) -> str | None:
    """An identity filter's value, or None when it names nothing: empty, or the
    SENTINEL the SDKs stamp on every call that names no user, session or run.
    With `wildcard`, "*" (every agent / session) names nothing too."""
    if value is None or value in ANONYMOUS_IDS or (wildcard and value == "*"):
        return None
    return value


def org_or_sentinel(org: str) -> str:
    """SENTINEL for an org that names none ("", "-" or "*"), so no org's erasure matches it."""
    return named(org, wildcard=True) or SENTINEL


def is_anonymous_user(user_id: str) -> bool:
    """Whether `user_id` names no user: the sentinel, or the empty string a stored row
    may carry."""
    return named(user_id) is None


def session_spellings(session_id: str) -> list[str]:
    """The stored session ids that mean `session_id`: no session is '-', or the empty
    string a stored row may carry, so either spelling is the other."""
    return [SENTINEL, ""] if named(session_id) is None else [session_id]


def same_session(a: str, b: str) -> bool:
    """Whether two stored session ids are one session ('-' and "" are both none)."""
    return b in session_spellings(a)


def present(value: Any) -> str | None:
    """An identity field as the gates read it: None when missing, blank or the
    "-" sentinel, else the value stripped."""
    return named(str(value or "").strip())


def names_session(session_id: str) -> bool:
    """Whether a session id names a session rather than "not given"."""
    return named(session_id.strip()) is not None


_NAMESPACE_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def validate_namespace_name(value: str) -> str:
    """Return the stripped name, or raise ``ValueError`` describing why it
    can't be used as a namespace."""
    v = (value or "").strip()
    if not v:
        raise ValueError("namespace name is empty")
    if len(v) > NAMESPACE_MAX_LEN:
        raise ValueError(
            f"namespace name is {len(v)} characters; the maximum is {NAMESPACE_MAX_LEN}"
        )
    if not _NAMESPACE_RE.fullmatch(v):
        raise ValueError(
            f"{v!r} is not a valid namespace name. Use lowercase letters, "
            "digits and hyphens, starting with a letter or digit "
            "(e.g. 'team-alpha')."
        )
    return v


def slugify(text: str, *, max_len: int) -> str:
    """Lowercase ASCII letters and digits, every other run collapsed to one
    hyphen, trimmed of hyphens, cut to `max_len`: "Custom Chat (loom bridge)"
    → "custom-chat-loom-bridge". A bare slug; callers add their prefix and
    their fallback for an empty result."""
    cleaned: list[str] = []
    prev_hyphen = False
    for ch in text.lower():
        if "a" <= ch <= "z" or "0" <= ch <= "9":
            cleaned.append(ch)
            prev_hyphen = False
        elif not prev_hyphen:
            cleaned.append("-")
            prev_hyphen = True
    return "".join(cleaned).strip("-")[:max_len]
