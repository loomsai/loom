"""The reason codes `knowledge.access.explain` gives for one mirrored copy agree with the
rule a read admits the copy by (`access_list.allows`) and the one search and listing
show it by (`access_list.discoverable`): a code that names a list entry appears exactly
when the list admits the person, `not_discoverable` exactly when search would leave an
admitted copy out, and the codes come in their one order."""

from __future__ import annotations

import random
from functools import partial

import pytest

from server.knowledge.domain.access_explain import ACCESS_CODES, is_person, list_reasons
from server.knowledge.domain.access_list import AccessList, allows, discoverable

ANA = "ana@example.com"
# The codes that name the list entry a reader is admitted by.
ADMITTING = frozenset({"anyone", "listed_owner", "listed_email", "listed_domain", "listed_group"})


@pytest.mark.parametrize(
    ("access", "kwargs", "reads", "codes"),
    [
        (AccessList(unread=True), {"fresh": True, "subject": "ana"}, False, ["list_unread"]),
        (AccessList(anyone=True), {"fresh": False, "subject": "ana"}, False, ["list_stale"]),
        (
            AccessList(anyone=True),
            {"fresh": True, "subject": "ana", "emails": frozenset({ANA})},
            True,
            ["anyone"],
        ),
        # Whom no list entry can name reads only a list open to anyone.
        (AccessList(anyone=True), {"fresh": True, "subject": ""}, True, ["anyone"]),
        (AccessList(emails=(ANA,)), {"fresh": True, "subject": ""}, False, ["not_listed"]),
        (
            AccessList(emails=(ANA,)),
            {"fresh": True, "subject": "ana", "emails": frozenset({ANA})},
            True,
            ["listed_email"],
        ),
        (
            AccessList(emails=(ANA,)),
            {"fresh": True, "subject": "ana"},
            False,
            ["no_verified_email", "not_listed"],
        ),
        (
            AccessList(domains=("example.com",)),
            {
                "fresh": True,
                "subject": "ana",
                "emails": frozenset({ANA}),
                "domains": frozenset({"example.com"}),
            },
            True,
            ["listed_domain", "not_discoverable"],
        ),
        # Search and listing show an org-wide copy on a source that sets the switch, and a
        # link-shared one to a reader a named entry admits.
        (
            AccessList(domains=("example.com",)),
            {
                "fresh": True,
                "subject": "ana",
                "emails": frozenset({ANA}),
                "domains": frozenset({"example.com"}),
                "opted_in": True,
            },
            True,
            ["listed_domain"],
        ),
        (
            AccessList(emails=(ANA,), anyone=True),
            {"fresh": True, "subject": "ana", "emails": frozenset({ANA}), "classified": True},
            True,
            ["anyone", "listed_email"],
        ),
        # Whom no entry can name finds no link-shared copy; a public one they do (above).
        (
            AccessList(anyone=True),
            {"fresh": True, "subject": "", "classified": True},
            True,
            ["anyone", "not_discoverable"],
        ),
        (
            AccessList(owner="ana-alias"),
            {"fresh": True, "subject": "ana", "canonical_owner": "Ana"},
            True,
            ["no_verified_email", "listed_owner"],
        ),
        # The owner as written is no match: only its canonical subject is.
        (
            AccessList(owner="ana"),
            {"fresh": True, "subject": "ana", "emails": frozenset({ANA})},
            False,
            ["not_listed"],
        ),
        (
            AccessList(groups=("eng@example.com",)),
            {
                "fresh": True,
                "subject": "ana",
                "emails": frozenset({ANA}),
                "groups": frozenset({"eng@example.com"}),
            },
            True,
            ["listed_group"],
        ),
        (
            AccessList(groups=("eng@example.com",)),
            {
                "fresh": True,
                "subject": "ana",
                "emails": frozenset({ANA}),
                "stale_groups": frozenset({"eng@example.com"}),
            },
            False,
            ["membership_stale", "not_listed"],
        ),
        # Group evidence for a group the list does not name admits nobody.
        (
            AccessList(groups=("eng@example.com",)),
            {
                "fresh": True,
                "subject": "ana",
                "emails": frozenset({ANA}),
                "groups": frozenset({"ops@example.com"}),
            },
            False,
            ["not_listed"],
        ),
    ],
)
def test_a_copy_is_explained_by_the_entries_that_decide_it(access, kwargs, reads, codes):
    assert list_reasons(access, **kwargs) == (reads, codes)


@pytest.mark.parametrize(
    ("principal", "person"),
    [
        ("ana", True),
        ("ana@example.com", True),
        ("sa:fleet:scout", False),
        ("SA:fleet:scout", False),
        ("agent:helper", False),
        ("group:eng", False),
        ("*", False),
        ("everyone", False),
    ],
)
def test_only_a_person_is_named_by_a_list_entry(principal, person):
    assert is_person(principal) is person


_EMAILS = ("ana@example.com", "bob@example.com", "cy@acme.test")
_DOMAINS = ("example.com", "acme.test")
_GROUPS = ("eng@example.com", "ops@acme.test")
_SUBJECTS = ("", "ana", "bob")


def _some(rng: random.Random, values: tuple[str, ...]) -> frozenset[str]:
    return frozenset(v for v in values if rng.random() < 0.3)


def test_the_codes_agree_with_the_rule_a_read_admits_by():
    rng = random.Random(1)
    for _ in range(2000):
        unread = rng.random() < 0.1
        access = (
            AccessList(unread=True)
            if unread
            else AccessList(
                emails=tuple(_some(rng, _EMAILS)),
                owner=rng.choice(("", "ana", "bob-alias")),
                groups=tuple(_some(rng, _GROUPS)),
                domains=tuple(_some(rng, _DOMAINS)),
                anyone=rng.random() < 0.15,
            )
        )
        subject = rng.choice(_SUBJECTS)
        kwargs = {
            "subject": subject,
            "canonical_owner": rng.choice(("", "ana", "bob")) if access.owner else "",
            "emails": _some(rng, _EMAILS),
            "domains": _some(rng, _DOMAINS),
            "groups": _some(rng, _GROUPS),
        }
        stale_groups = _some(rng, _GROUPS) - kwargs["groups"]
        fresh = rng.random() < 0.85
        source = {"opted_in": rng.random() < 0.3, "classified": rng.random() < 0.5}

        reads, codes = list_reasons(
            access, fresh=fresh, stale_groups=stale_groups, **kwargs, **source
        )

        assert reads == (fresh and allows(access, **kwargs))
        shown = discoverable(access, **source, admits=partial(allows, **kwargs))
        assert ("not_discoverable" in codes) == (reads and not shown)
        assert reads == bool(ADMITTING.intersection(codes))
        assert codes, "every copy is explained by at least one code"
        assert len(set(codes)) == len(codes)
        assert codes == sorted(codes, key=ACCESS_CODES.index)
        if not reads:
            assert {"not_listed", "list_stale", "list_unread"}.intersection(codes)
