"""The mirrored-item rule, `catalog_card.visible_item`, over every input, and the viewer
the catalogue builds from the caller's grants."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.app import catalog
from server.knowledge.domain.catalog_card import Viewer, access_digest, visible_item
from server.operations.base import Role

MEMBER = Viewer(namespace_admin=False, platform_admin=False)
ADMIN = Viewer(namespace_admin=True, platform_admin=False)
PLATFORM = Viewer(namespace_admin=False, platform_admin=True)
BOTH = Viewer(namespace_admin=True, platform_admin=True)
VIEWERS = (MEMBER, ADMIN, PLATFORM, BOTH)

# The rule as a table: (item_private, mirrored, admitted) and what MEMBER, ADMIN, PLATFORM
# and BOTH see. An item every reader of the namespace sees is full; a mirrored item is
# full when its access lists admit the reader, and to a platform admin; a namespace admin
# sees any other by name; anyone else sees nothing.
RULE = {
    (False, False, False): ("full", "full", "full", "full"),
    (False, False, True): ("full", "full", "full", "full"),
    (False, True, False): ("hidden", "name_only", "full", "full"),
    (False, True, True): ("full", "full", "full", "full"),
    (True, False, False): ("hidden", "name_only", "full", "full"),
    (True, False, True): ("hidden", "name_only", "full", "full"),
    (True, True, False): ("hidden", "name_only", "full", "full"),
    (True, True, True): ("full", "full", "full", "full"),
}


@pytest.mark.parametrize(
    ("item_private", "mirrored", "admitted", "viewer", "seen"),
    [
        (*inputs, v, seen)
        for inputs, row in RULE.items()
        for v, seen in zip(VIEWERS, row, strict=True)
    ],
)
def test_visible_item_follows_the_rule(
    item_private: bool, mirrored: bool, admitted: bool, viewer: Viewer, seen: str
) -> None:
    assert visible_item(item_private, mirrored, admitted, viewer) == seen


# A channel waiting for its notice has no copies, so no access list admits anyone: a
# public one shows to every reader, a private one to an admin alone, whether its source is
# mirrored or the reader admitted.
PENDING = {False: ("full", "full", "full", "full"), True: ("hidden", "full", "full", "full")}


@pytest.mark.parametrize(
    ("item_private", "mirrored", "admitted", "viewer", "seen"),
    [
        (private, mirrored, admitted, v, seen)
        for private, row in PENDING.items()
        for mirrored in (False, True)
        for admitted in (False, True)
        for v, seen in zip(VIEWERS, row, strict=True)
    ],
)
def test_a_waiting_channel_shows_by_its_privacy_alone(
    item_private: bool, mirrored: bool, admitted: bool, viewer: Viewer, seen: str
) -> None:
    assert visible_item(item_private, mirrored, admitted, viewer, pending=True) == seen


def test_the_access_digest_keys_only_a_mirrored_list() -> None:
    assert access_digest('{"users":["m@example.com"]}', mirrored=False) == ""
    one = access_digest('{"users":["m@example.com"]}', mirrored=True)
    assert len(one) == 64
    assert one != access_digest('{"users":["o@example.com"]}', mirrored=True)
    assert access_digest("", mirrored=True) != ""  # a list that admits no one is one row too


@pytest.mark.parametrize(("reach", "admin"), [(True, True), (False, False), (None, False)])
def test_an_unverifiable_admin_grant_is_no_grant(
    monkeypatch: pytest.MonkeyPatch, reach: bool | None, admin: bool
) -> None:
    asked: list[Any] = []

    async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
        asked.append((org, namespace, role))
        return reach

    monkeypatch.setattr(catalog.authz, "row_reach", row_reach)
    viewer = asyncio.run(catalog._viewer(None, "acme", "team"))
    assert viewer == Viewer(namespace_admin=admin, platform_admin=False)
    assert asked == [("acme", "team", Role.ADMIN)]
