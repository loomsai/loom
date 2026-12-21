"""The name rule for new orgs (docs/architecture/cells.md, "The org directory"): a DNS
label, so every new org can have a host of its own, and not a reserved name. An org that
existed before the rule keeps its name and is recorded with `legacy_name`."""

from __future__ import annotations

import hashlib
import re
import string
from collections.abc import Iterable
from typing import Literal

from server.core.listed_names import quoted_name

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Host labels a deployment serves itself under: an org of one of these names would shadow
# them. Sign-up and a cell's newly configured orgs refuse one, a platform admin's org.create
# may take one, and an org of one of these names has no org host.
BUILT_IN_RESERVED = frozenset(
    {"www", "api", "app", "admin", "auth", "login", "oauth", "mail", "status", "docs", "mcp"}
)
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
DISPLAY_NAME_MAX_BYTES = 200  # not a setting: a label shown in lists, not a document

# What made a directory row: org.create, the backfill of an org placed before the
# directory, the cell's configuration, a verified self-service sign-up, or a first platform
# sign-in under `oidc_jit_org_mode=personal` (a personal org).
OrgOrigin = Literal["admin", "backfill", "config", "self_service", "jit"]
# The prefix of a personal org's generated name (`u-` and 12 base32 characters): no chosen
# name takes it, so a generated name never collides with one. An org named so before the
# rule keeps its name.
PERSONAL_PREFIX = "u-"
# The states org.update writes: a create, backfill and the configuration write `active`,
# and only org.update moves an org between the two. With a router, the release before this
# one already refuses every state but `active` (docs/architecture/rolling-upgrades.md, rule
# 3); with none, `local_orgs.update` waits for every replica to refuse it.
OrgState = Literal["active", "suspended"]
# The states of a deletion, which no write undoes: org.delete moves a suspended org to
# `deleting`, and the org_delete job to `deleted` once nothing of it is left. Both refuse
# the org as `suspended` does, in this build and the one before it.
DELETING = "deleting"
DELETED = "deleted"
RETIRED = (DELETING, DELETED)


def reserved(extra: Iterable[str] = ()) -> frozenset[str]:
    """The reserved names: the built-in list, LOOM_ORG_RESERVED_NAMES and `extra`, which
    `directory.reserved_for` fills with the first labels of the cells' hosts and of the
    shared host."""
    from server.settings import settings

    configured = (n.strip() for n in settings.org_reserved_names.split(","))
    return BUILT_IN_RESERVED | {n for n in configured if n} | set(extra)


def request_hash(name: str, display_name: str, origin: str, nonce: str = "") -> bytes:
    """A create request's SHA-256 over its length-prefixed fields, so the same request,
    however its fields were ordered on the wire, hashes the same. A sign-up's link nonce
    is a fourth field; a platform admin's create has none."""
    digest = hashlib.sha256()
    for field in (name, display_name, origin, *([nonce] if nonce else [])):
        raw = field.encode()
        digest.update(len(raw).to_bytes(4, "big") + raw)
    return digest.digest()


def spelling_key(name: str) -> str:
    """`name` lowered as the placements' `lower(org)` lowers it under the "C" collation,
    ASCII letters only: two names with one key spell one org."""
    return name.translate(_ASCII_LOWER)


def label_refusal(name: str) -> str:
    """Why `name` is not a DNS label a new org may take ('' when it is)."""
    if not _LABEL.fullmatch(name):
        return (
            f"org name {quoted_name(name)} is not a DNS label: 1 to 63 of a-z, 0-9 and '-', "
            "starting and ending with a letter or digit"
        )
    if name.startswith("xn--"):
        return f"org name {quoted_name(name)} starts with 'xn--', the prefix of an encoded name"
    return ""


def refusal(name: str, taken: frozenset[str], *, reserved_ok: bool = False) -> str:
    """Why `name` cannot be a new org ('' when it can); `taken` is `reserved()`."""
    if reason := label_refusal(name):
        return reason
    if name in taken and not reserved_ok:
        return f"org name {quoted_name(name)} is reserved"
    return ""


def chosen_refusal(name: str, taken: frozenset[str], *, reserved_ok: bool = False) -> str:
    """`refusal` for a name a person or an operator chose (org.create, a self-service
    sign-up, a newly configured org), which may not take a personal org's prefix either."""
    if reason := refusal(name, taken, reserved_ok=reserved_ok):
        return reason
    if name.startswith(PERSONAL_PREFIX):
        return (
            f"org name {quoted_name(name)} starts with {PERSONAL_PREFIX!r}, "
            "the prefix of personal orgs"
        )
    return ""


def legacy(name: str, taken: frozenset[str]) -> bool:
    """Whether an org already placed under `name` is outside the rule: it keeps its name,
    and gets no org host."""
    return bool(refusal(name, taken))


def pattern_refusal(pattern: str) -> str:
    """Why a trailing-star end-user org pattern ('acme-*') admits no name the rule accepts
    ('' when its literal prefix can begin one)."""
    prefix = pattern.removesuffix("*")
    if prefix and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,61}", prefix):
        return f"org pattern {pattern!r} cannot begin a DNS-label org name"
    if prefix.startswith("xn--"):
        return f"org pattern {pattern!r} admits only names starting with 'xn--'"
    return ""


def display_name_refusal(display_name: str) -> str:
    size = len(display_name.encode())
    if 1 <= size <= DISPLAY_NAME_MAX_BYTES and display_name.strip() == display_name:
        return ""
    return (
        f"a display name is 1 to {DISPLAY_NAME_MAX_BYTES} bytes with no leading or trailing space"
    )


def display_for(org: str) -> str:
    """The display name of an org registered under its own name: its first
    DISPLAY_NAME_MAX_BYTES bytes, cut at a character."""
    shown = org.encode()[:DISPLAY_NAME_MAX_BYTES].decode(errors="ignore").strip()
    return shown or org[:1]
