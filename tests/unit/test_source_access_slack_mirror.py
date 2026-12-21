"""The read of a member-access `slack` source's copies (`source_access.ReadPlan`): under a
fresh listing row a reader its access list names is admitted, and a viewer it does not
name, a service token and a token that reads for another are not; a listing row older
than knowledge_source_acl_stale_seconds admits nobody. Over the plan tests' fixture, with
a mirrored copy's address."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Any

import pytest

from server.auth.reader_identity import ReaderIdentity
from server.knowledge.app import source_access as app
from tests.unit.test_source_access_plan import NOW, SID, candidate
from tests.unit.test_source_access_plan import world as world  # the fixture

URI = f"slack://T0123ABCD/G0123SECR/1765627200.000000#{SID}"


@pytest.fixture
def copy(world: dict[str, Any]) -> dict[str, Any]:
    """The plan fixture's copy at a member-access source's address, its list naming the
    fixture's reader alone."""
    world["doc"]["source_uri"] = URI
    return world


async def _admitted() -> int:
    plan = await app.prepare("acme", ["docs"])
    return len(await plan.check([candidate(source_uri=URI)], chunks=True))


async def test_a_member_the_list_names_is_admitted_under_a_fresh_listing(
    copy: dict[str, Any],
) -> None:
    assert await _admitted() == 1


async def test_a_viewer_the_list_does_not_name_is_not_admitted(copy: dict[str, Any]) -> None:
    copy["reader"].return_value = ReaderIdentity("kim", frozenset({"kim@example.com"}), frozenset())
    assert await _admitted() == 0


@pytest.mark.parametrize(
    "claims",
    [{"is_service_account": True}, {"read_user_id": "lee"}, {"agent_principal": "agent-1"}],
    ids=["service", "end-user", "agent"],
)
async def test_a_service_token_or_one_that_reads_for_another_is_not_admitted(
    copy: dict[str, Any], monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]
) -> None:
    auth = dataclasses.replace(app.current_auth(), **claims)
    monkeypatch.setattr(app, "current_auth", lambda: auth)
    assert await _admitted() == 0


async def test_a_listing_older_than_the_bound_admits_nobody(copy: dict[str, Any]) -> None:
    copy["listings"].return_value[0]["started_at"] = NOW - timedelta(seconds=3601)
    assert await _admitted() == 0
