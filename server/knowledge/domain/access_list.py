"""A mirrored document's permission list: who the store lets read it
(docs/architecture/document-sources.md, The permission list). Stored as canonical JSON in
`loom.documents.access_json`; `unread` is stored empty, and an empty or unreadable value
reads `unread`, which admits nobody."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from typing import Any

from server.knowledge.domain import document_access

# Every Drive role on the whole file reads it; any other role (`published_reader`, or
# one this module does not know) admits nobody.
_DRIVE_ROLES = frozenset({"owner", "organizer", "fileOrganizer", "writer", "commenter", "reader"})

# How a document is shared, from its writer or derived from its entries
# (`effective_discoverability`): to its owner, to named people, to groups, to everyone of
# a domain, to anyone holding its link, or to anyone who finds it.
DISCOVERABILITY = ("owner", "named", "group", "org", "link", "public")
# The classes search and listing leave out for a reader no entry names, unless the source
# sets `discover_org_wide`: a fetch by address still serves them.
UNDISCOVERABLE_CLASSES = frozenset({"org", "link"})
# The migration whose build first reads `discoverability` in a stored list: a writer
# stores it only once every live process runs it, since an older build reads a list with
# a key it does not know as unread.
DISCOVERABILITY_MIGRATION = 310


def _is_str_list(values: Any) -> bool:
    return isinstance(values, list) and all(isinstance(v, str) for v in values)


def _names(values: Iterable[Any]) -> tuple[str, ...]:
    """The non-empty strings, stripped, lower-cased, distinct and sorted; anything else
    is dropped."""
    return tuple(sorted({v.strip().lower() for v in values if isinstance(v, str) and v.strip()}))


@dataclass(frozen=True)
class AccessList:
    """Who the store lets read a mirrored document. `owner` is a connected source's
    owner subject. `unread`: no current list is known; it admits nobody. `emails`,
    `groups` and `domains` are kept in the spelling `_names` gives them."""

    emails: tuple[str, ...] = ()
    owner: str = ""
    groups: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    anyone: bool = False
    unread: bool = False
    # When a worker read the list upstream, ISO 8601 with an offset; '' for a list the
    # sync read itself, whose source's listing time is its evidence.
    checked_at: str = ""
    # One of DISCOVERABILITY, as the writer classed the share; '' derives it from the
    # entries (`effective_discoverability`).
    discoverability: str = ""

    def __post_init__(self) -> None:
        for name in ("emails", "groups", "domains"):
            object.__setattr__(self, name, _names(getattr(self, name)))
        if self.unread and (
            self.emails or self.groups or self.domains or self.anyone or self.owner
        ):
            raise ValueError("an unread list cannot name anyone")
        if self.checked_at and (self.unread or _checked_time(self.checked_at) is None):
            raise ValueError("checked_at is a time with an offset, on a list that was read")
        if self.discoverability and (self.unread or self.discoverability not in DISCOVERABILITY):
            raise ValueError("discoverability is a known class, on a list that was read")


def _checked_time(value: object) -> datetime | None:
    """`value` as an aware time; None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


UNREAD = AccessList(unread=True)


def common(a: AccessList, b: AccessList) -> AccessList:
    """Who both lists admit, entry by entry: never wider than either, and `unread` if
    either is."""
    if a.unread or b.unread:
        return UNREAD
    return AccessList(
        emails=tuple(set(a.emails) & set(b.emails)),
        owner=a.owner if a.owner == b.owner else "",
        groups=tuple(set(a.groups) & set(b.groups)),
        domains=tuple(set(a.domains) & set(b.domains)),
        anyone=a.anyone and b.anyone,
        # The older read: both are written in UTC (`AccessListIn.to_domain`).
        checked_at=min(a.checked_at, b.checked_at) if a.checked_at and b.checked_at else "",
    )


def owned_by(access: AccessList, owner: str) -> AccessList:
    """`access` as read through `owner`'s own account: being read by that account proves
    the owner arm even when the store withholds the share list (`unread`), and the
    explicit shares read with it remain."""
    return replace(access if not access.unread else AccessList(), owner=owner)


def to_json(access: AccessList) -> str:
    """The stored form; `unread` is stored empty, as every other writer stores it. A list
    with no `checked_at` or no `discoverability` is stored without the key, as a build
    before it stored one."""
    if access.unread:
        return ""
    data = asdict(access)
    for key in ("checked_at", "discoverability"):
        if not data[key]:
            del data[key]
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def from_json(text: str) -> AccessList:
    """The stored list; `unread` for an empty or unreadable value, one without
    `unread: false`, one with a key it does not know, or one with a field or an entry of
    the wrong type, `checked_at` included when it is no time with an offset and
    `discoverability` when it is no class of DISCOVERABILITY."""
    try:
        data = json.loads(text) if text else None
    except ValueError:
        return UNREAD
    if not isinstance(data, dict) or data.get("unread") is not False:
        return UNREAD
    if set(data) - {f.name for f in fields(AccessList)}:
        return UNREAD  # a key a later build added may narrow the list
    emails = data.get("emails", [])
    groups = data.get("groups", [])
    domains = data.get("domains", [])
    owner = data.get("owner", "")
    anyone = data.get("anyone", False)
    checked_at = data.get("checked_at", "")
    discoverability = data.get("discoverability", "")
    if not (
        all(_is_str_list(v) for v in (emails, groups, domains))
        and isinstance(owner, str)
        and isinstance(anyone, bool)
        and (checked_at == "" or _checked_time(checked_at) is not None)
        and (discoverability == "" or discoverability in DISCOVERABILITY)
    ):
        return UNREAD
    return AccessList(
        emails=tuple(emails),
        owner=owner,
        groups=tuple(groups),
        domains=tuple(domains),
        anyone=anyone,
        checked_at=checked_at,
        discoverability=discoverability,
    )


# The characters the stored keys' expression trims from each entry (`trimBoth`).
_TRIM = "".join(map(chr, (9, 10, 11, 12, 13, 28, 29, 30, 31, 32)))


def access_keys(access: AccessList) -> list[str]:
    """The keys `loom.documents.access_keys` holds for a row stored with `to_json(access)`,
    in the order its MATERIALIZED expression gives them and each once: `e:<email>`,
    `d:<domain>`, `owner`, `group`, `anyone`, `email_unicode`, `domain_unicode`. [] for
    an unread list, which is stored empty."""
    if access.unread:
        return []
    keys = [f"e:{e.strip(_TRIM).lower()}" for e in access.emails]
    keys += [f"d:{d.strip(_TRIM).lower()}" for d in access.domains]
    keys += ["owner"] * bool(access.owner) + ["group"] * bool(access.groups)
    keys += ["anyone"] * access.anyone
    keys += ["email_unicode"] * any(not e.isascii() for e in access.emails)
    keys += ["domain_unicode"] * any(not d.isascii() for d in access.domains)
    return list(dict.fromkeys(keys))


def entry_count(access: AccessList) -> int:
    """The entries a list names: its emails, groups and domains."""
    return len(access.emails) + len(access.groups) + len(access.domains)


def fresh(access: AccessList, *, bound_s: int, now: datetime) -> bool:
    """Whether a worker's list was read upstream within `bound_s` of `now`: False for an
    unread list, one with no `checked_at`, and one past the bound or from a future
    clock."""
    if access.unread or not access.checked_at:
        return False
    return document_access.fresh(_checked_time(access.checked_at), now, bound_s)


def allows(
    access: AccessList,
    *,
    subject: str,
    emails: frozenset[str] = frozenset(),
    domains: frozenset[str] = frozenset(),
    groups: frozenset[str] = frozenset(),
    canonical_owner: str = "",
) -> bool:
    """Match verified identity and fresh source-scoped group evidence to a strict list.

    The caller canonicalizes `access.owner` uncached. A subject-shaped email proves
    no email or domain, and a caller with no person can match only `anyone`.
    """
    if access.unread:
        return False
    if access.anyone:
        return True
    if not subject:
        return False
    return bool(
        (access.owner and canonical_owner and canonical_owner.lower() == subject.lower())
        or emails.intersection(access.emails)
        or domains.intersection(access.domains)
        or groups.intersection(access.groups)
    )


def named_only(access: AccessList) -> AccessList:
    """`access` without its `domains` and `anyone` entries: the readers it names by owner,
    email or group, whom `allows` over it admits."""
    return replace(access, domains=(), anyone=False)


def effective_discoverability(access: AccessList, *, classified: bool) -> str:
    """The list's class: the one its writer stored, else the widest its entries give.
    `anyone` is `link` on a source whose writer classes its lists (`classified`), where a
    list stored without a class was shared by link, and `public` on a source that keeps
    only the shares its upstream lets anyone find; then `domains` is `org`, `groups`
    `group`, `emails` `named` and `owner` `owner`. '' for a list that is unread or names
    nobody."""
    if access.unread:
        return ""
    if access.discoverability:
        return access.discoverability
    if access.anyone:
        return "link" if classified else "public"
    for entries, kind in (
        (access.domains, "org"),
        (access.groups, "group"),
        (access.emails, "named"),
        (access.owner, "owner"),
    ):
        if entries:
            return kind
    return ""


def discoverable(
    access: AccessList, *, opted_in: bool, classified: bool, admits: Callable[[AccessList], bool]
) -> bool:
    """Whether search and listing show a copy under `access` to a reader `access` admits:
    always on a source that sets `discover_org_wide` (`opted_in`) and for a class outside
    UNDISCOVERABLE_CLASSES (`effective_discoverability` with `classified`), else only when
    `admits`, the reader's admission rule, admits them by the list's owner, email and group
    entries alone (`named_only`). A fetch by address does not ask."""
    return (
        opted_in
        or effective_discoverability(access, classified=classified) not in UNDISCOVERABLE_CLASSES
        or admits(named_only(access))
    )


def candidate_keys(*, subject: str, emails: frozenset[str], domains: frozenset[str]) -> list[str]:
    """Coarse candidates only; the current strict permission list still decides.

    Unicode buckets avoid mismatches between database and Python normalization.
    Owner aliases and group membership are resolved after candidate selection.
    """
    keys = ["anyone"]
    if subject:
        keys.append("owner")
        if emails:
            keys.extend(["group", "email_unicode", *("e:" + e for e in sorted(emails))])
        if domains:
            keys.extend(["domain_unicode", *("d:" + d for d in sorted(domains))])
    return keys


def from_drive_permissions(permissions: list[dict[str, Any]] | None) -> AccessList:
    """The list a `shared` source reads from a Drive file's `permissions`; `unread` when
    the file has no `permissions` field. A deleted, link-only or one-view (`view`)
    permission, and a type or role this module does not know, admit nobody
    (docs/architecture/document-sources.md, Who may read)."""
    if permissions is None:
        return UNREAD
    emails: list[Any] = []
    groups: list[Any] = []
    domains: list[Any] = []
    anyone = False
    for p in permissions:
        if p.get("deleted") or p.get("view") or p.get("role") not in _DRIVE_ROLES:
            continue
        kind = p.get("type")
        if kind == "user":
            emails.append(p.get("emailAddress"))
        elif kind == "group":
            groups.append(p.get("emailAddress"))
        elif kind == "domain" and p.get("allowFileDiscovery") is True:
            domains.append(p.get("domain"))
        elif kind == "anyone" and p.get("allowFileDiscovery") is True:
            anyone = True
    return AccessList(
        emails=tuple(emails), groups=tuple(groups), domains=tuple(domains), anyone=anyone
    )


__all__ = [
    "DISCOVERABILITY",
    "DISCOVERABILITY_MIGRATION",
    "UNDISCOVERABLE_CLASSES",
    "UNREAD",
    "AccessList",
    "access_keys",
    "allows",
    "candidate_keys",
    "common",
    "discoverable",
    "effective_discoverability",
    "entry_count",
    "fresh",
    "from_drive_permissions",
    "from_json",
    "named_only",
    "owned_by",
    "to_json",
]
