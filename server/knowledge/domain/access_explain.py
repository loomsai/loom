"""Why a person can or cannot read one item, as the closed reason codes
`knowledge.access.explain` answers: never a title, a text, a name or a count. Pure: the
handler reads the evidence and `list_reasons` judges a mirrored copy's list with the
rules a read admits it by (`access_list.allows`) and search and listing show it by
(`access_list.discoverable`)."""

from __future__ import annotations

from functools import partial
from typing import Literal, get_args

from server.core.principals import AGENT, EVERYONE, GROUP, SERVICE_ACCOUNT
from server.knowledge.domain.access_list import AccessList, allows, discoverable

# Each code once, in the order an answer lists them.
AccessCode = Literal[
    # No such item in the namespace, or one the caller may not explain.
    "item_not_found",
    # A grant gives the person viewer on the namespace (on a shared collection a group's or
    # everyone's counts too, there or above), or the namespace is their personal one.
    "namespace_grant",
    # No grant, but the person is an org admin: viewer on a namespace that is not
    # restricted, a repository or a shared collection.
    "org_admin",
    # No grant, but the deployment names the person a platform admin: viewer on a namespace
    # that is not restricted, or is a configured repository.
    "platform_admin",
    # Neither a grant nor an admin role gives the person viewer on the namespace.
    "no_namespace_grant",
    # A bot, an agent or a group: an access list admits people, so only `anyone` admits it.
    "not_a_person",
    # The address ties to more than one account, so nothing is judged for it.
    "identity_ambiguous",
    # The person has no verified email: email, domain and group entries cannot match.
    "no_verified_email",
    # Reads leave the copy out: it is a copy of a source assigned to a worker whose
    # connection nobody verified within the bound, or whose copies a switch to mirrored
    # access left in the namespace. Nobody reads it, whatever its list says.
    "copy_withheld",
    # The copy has no current access list: nobody reads it.
    "list_unread",
    # The copy's list, or its source's listing, is older than the source's bound.
    "list_stale",
    # The list admits anyone.
    "anyone",
    # The person owns the copy.
    "listed_owner",
    # A verified email of the person is on the list.
    "listed_email",
    # The person's verified domain is on the list.
    "listed_domain",
    # The person is in a listed group, its membership read within the bound.
    "listed_group",
    # A listed group holds the person, but its membership was read past the bound.
    "membership_stale",
    # No entry of the list names the person, or the copy is a worker's for its owner alone.
    "not_listed",
    # The list admits the person, but search and listing leave the copy out for them: an
    # org-wide or link-shared copy, of a source that does not set `discover_org_wide`, whose
    # owner, email and group entries do not name them. A fetch by its address serves it.
    "not_discoverable",
]
ACCESS_CODES: tuple[AccessCode, ...] = get_args(AccessCode)


def is_person(principal: str) -> bool:
    """Whether a list entry can name `principal`: not a service account, an agent, a
    group or everyone."""
    lowered = principal.lower()
    return lowered not in ("", "*", EVERYONE) and not lowered.startswith(
        (SERVICE_ACCOUNT, AGENT, GROUP)
    )


def list_reasons(
    access: AccessList,
    *,
    fresh: bool,
    subject: str,
    canonical_owner: str = "",
    emails: frozenset[str] = frozenset(),
    domains: frozenset[str] = frozenset(),
    groups: frozenset[str] = frozenset(),
    stale_groups: frozenset[str] = frozenset(),
    opted_in: bool = False,
    classified: bool = False,
) -> tuple[bool, list[AccessCode]]:
    """Whether a mirrored copy's `access` admits the person `subject`, and the codes that
    say why, in `ACCESS_CODES` order. `fresh`: the copy's evidence (its own list's read
    time, or its source's listing) is within its source's bound. `groups` are the listed
    groups whose membership, read within the bound, holds one of the person's verified
    `emails`; `stale_groups` those read past it. An empty `subject` is no person, whom
    only `anyone` admits. Admission is `allows` on the same inputs, as a read judges it.
    `opted_in`: the copy's source sets `discover_org_wide`; `classified`: its writer
    classes its lists. With them, an admitted copy that search and listing leave out
    (`access_list.discoverable`) adds `not_discoverable`."""
    if access.unread:
        return False, ["list_unread"]
    if not fresh:
        return False, ["list_stale"]
    admits = partial(
        allows,
        subject=subject,
        emails=emails,
        domains=domains,
        groups=groups,
        canonical_owner=canonical_owner,
    )
    reads = admits(access)
    hidden = reads and not discoverable(
        access, opted_in=opted_in, classified=classified, admits=admits
    )
    person = bool(subject)
    hits: tuple[tuple[AccessCode, bool], ...] = (
        ("no_verified_email", person and not emails),
        ("anyone", access.anyone),
        (
            "listed_owner",
            person
            and bool(access.owner and canonical_owner)
            and canonical_owner.lower() == subject.lower(),
        ),
        ("listed_email", person and not emails.isdisjoint(access.emails)),
        ("listed_domain", person and not domains.isdisjoint(access.domains)),
        ("listed_group", person and not groups.isdisjoint(access.groups)),
        ("membership_stale", person and not stale_groups.isdisjoint(access.groups)),
        ("not_listed", not reads),
        ("not_discoverable", hidden),
    )
    return reads, [code for code, hit in hits if hit]


__all__ = ["ACCESS_CODES", "AccessCode", "is_person", "list_reasons"]
