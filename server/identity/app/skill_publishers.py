"""Who may publish a draft, as far as the server can see: the hint a save, a fork and a
read of a draft answer (`no_publisher`, `self_publish`, `publishers`, `next`).

A publish needs a person who administers the namespace: one who saved no part of the
draft, or, where the namespace's review rule is off, the caller themselves on their own
call (`server.identity.app.reviewers.reviews_own`). `publishing_of` reads the rule, the
caller's role and at most a few live admin grants. It is a hint computed on each answer:
it decides no publish, and a read that fails leaves the answer without what it would
have said.

What the grants cannot show: an org administrator and a token that carries the admin
role publish without a grant, so `no_publisher` can be answered while someone may
publish; it is not when that someone is the caller. A grant to a group counts as an
administrator, although it may name no person; a service account's (`sa:`) does not.
The rule is read as a decision reads it (`review_routes.rule_on`); the grants are read
without sequential consistency, so the hint may trail a grant another replica wrote."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import NamedTuple

from server.auth import context
from server.auth.authz import CachedGate
from server.auth.single_user import reachable_only_locally, single_user_person
from server.identity.app import reviewers
from server.identity.domain.skill_decide import no_publisher
from server.identity.store import grants as grants_repo
from server.memory.app import review_routes
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

# How many admin grant subjects `publishers` names; the grants are read one row past it.
PUBLISHERS_NAMED = 3


class Publishing(NamedTuple):
    """`no_publisher`: why the draft may have nobody to publish it (`no_publisher`), ''
    when someone may. `self_publish`: the caller's person may publish it themselves
    although they contributed to it. `publishers`: admin grant subjects other than the
    caller who may publish it, at most `PUBLISHERS_NAMED`; `more`: the grants name more."""

    no_publisher: str = ""
    self_publish: bool = False
    publishers: tuple[str, ...] = ()
    more: bool = False


async def publishing_of(org: str, namespace: str, contributors: Sequence[str]) -> Publishing:
    """Who may publish a draft of `namespace` that `contributors` saved, for the caller.

    Without sign-in a call without a token reads no grant: the one user of a server only
    this machine reaches publishes its own drafts (from the dashboard, the CLI or an SDK:
    `reviewers.Reviewer.single_user`), and on any other server that call is no person.
    A call with a token, with sign-in or without it, is judged by its person: they
    publish it themselves where the rule is off and they administer the namespace,
    signed in as themselves, from the dashboard, the CLI or an SDK, whatever token this
    call carries (`reviewers.own_call` judges the publish). They publish it as a reviewer
    where they administer it as a person and saved none of it (their subject alone is
    compared: no alias is read). The grants named are those of others than the
    contributors where the rule is on, and of others than the caller where it is off.
    A rule that cannot be read leaves the answer empty, as grants that cannot be read
    leave it without names."""
    if not settings.auth_actually_required() and context.current_auth() is None:
        single_user = settings.effective_identity_provider() == "single-user"
        if single_user and reachable_only_locally():
            return Publishing(self_publish=bool(single_user_person()))
        return Publishing(no_publisher(False, 0))
    # The subject comes from the token, so a role that cannot be read still leaves the
    # caller out of the publishers named; where the role decides whether the caller
    # publishes, no wait is answered either.
    auth = reviewers.person()
    subject = auth.subject if auth is not None else ""
    role_read = True
    try:
        admin = auth is not None and await CachedGate(auth, org).admits(namespace, Role.ADMIN)
    except Exception as e:  # noqa: BLE001 — a hint must not fail a read or a save that is already written
        log.warning("skill: the role of the caller on %s/%s was not read: %r", org, namespace, e)
        admin, role_read = False, False
    try:
        rule_on = await review_routes.rule_on(org, namespace)
    except Exception as e:  # noqa: BLE001 — a hint must not fail a read or a save that is already written
        log.warning("skill: the review rule of %s/%s was not read: %r", org, namespace, e)
        return Publishing()
    self_publish = admin and not rule_on
    independent = reviewers.independent({subject.casefold()}, contributors)
    reviews = admin and independent
    excluding = list(contributors) if rule_on else [subject] if subject else []
    try:
        named = await grants_repo.active_admin_subjects(
            org, namespace, excluding=excluding, limit=PUBLISHERS_NAMED + 1
        )
    except Exception as e:  # noqa: BLE001 — a hint must not fail a read or a save that is already written
        log.warning("skill: the admin grants of %s/%s were not read: %r", org, namespace, e)
        return Publishing(self_publish=self_publish)
    # Under the rule a contributor waits for another administrator whatever its role.
    role_decides = not rule_on or independent
    unknown = role_decides and not role_read
    waits = "" if self_publish or reviews or unknown else no_publisher(True, len(named))
    return Publishing(
        waits,
        self_publish,
        tuple(named[:PUBLISHERS_NAMED]),
        len(named) > PUBLISHERS_NAMED,
    )
