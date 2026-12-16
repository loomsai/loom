"""The graph reads and the tracker's duplicate check say what a date did to the answer.

`as_of` on `facts.list`, `facts.related`, `facts.traverse` and `facts.path` filters
today's graph by a date, and on `tracker.duplicate_check` it walls the candidates. Each
answers with a coverage block when the field is sent, and refuses `known_as_of`, which
none of them has.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity, past_rate_limit
from tests.integration.test_past_time_get import _now, _post

pytestmark = pytest.mark.usefixtures("ch_target_required")

_ARGS: dict[str, dict[str, Any]] = {
    "facts.list": {"entity": "alice"},
    "facts.related": {"entity": "alice"},
    "facts.traverse": {"seed_entity": "alice"},
    "facts.path": {"entity_a": "alice", "entity_b": "acme"},
}


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "facts-coverage")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


def _body(me: dict[str, str], op: str, **fields: Any) -> dict[str, Any]:
    return {"org": me["org"], "namespace": me["namespace"], **_ARGS[op], **fields}


@pytest.mark.parametrize("op", sorted(_ARGS))
async def test_facts_as_of_carries_today_only(client, me, op: str) -> None:
    """A graph read that sent `as_of` says the graph is today's: level `today_only`, the
    `todays` gap, never complete. A read without it carries no block."""
    then = _now() - timedelta(days=30)
    r = await past_rate_limit(lambda: _post(client, op, _body(me, op, as_of=then.isoformat())))
    assert r.status_code == 200, r.text
    cov = r.json()["coverage"]
    assert cov["clock"] == "world" and cov["record_defaulted"] is True
    assert cov["as_of"].startswith(then.strftime("%Y-%m-%dT%H:%M:%S"))
    assert cov["namespace"] == me["namespace"] and cov["complete"] is False
    assert cov["kinds"][0] == {
        "kind": "graph",
        "level": "today_only",
        "retained_from": None,
        "reason": "the graph is read as projected today",
    }
    assert {kind["level"] for kind in cov["kinds"][1:]} == {"none"}
    assert cov["gaps"] == [{"kind": "graph", "reason": "todays", "count": None}]
    assert "today's" in cov["summary"]
    plain = await past_rate_limit(lambda: _post(client, op, _body(me, op)))
    assert plain.status_code == 200, plain.text
    assert plain.json()["coverage"] is None
    # the empty answer of a graph with no edge valid then is the answer with no date
    dated = {k: v for k, v in r.json().items() if k != "coverage"}
    assert dated == {k: v for k, v in plain.json().items() if k != "coverage"}


@pytest.mark.parametrize("op", sorted(_ARGS))
@pytest.mark.parametrize("field", ["known_as_of", "as_of_basis"])
async def test_facts_known_as_of_refused(client, me, op: str, field: str) -> None:
    """The graph keeps no history: a record time, or a basis that makes `as_of` one, is
    refused, never dropped."""
    value = _now().isoformat() if field == "known_as_of" else "knowledge_time"
    r = await past_rate_limit(lambda: _post(client, op, _body(me, op, **{field: value})))
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "PAST_TIME_UNSUPPORTED" and detail["unsupported_args"] == [field]


async def test_duplicate_check_as_of_carries_coverage(client, me) -> None:
    """A walled duplicate check says which part of its answer is as of the instant and
    which is today's; one with no wall, or with the empty wall that means now, carries
    no block."""
    then = _now() - timedelta(days=30)
    body = {"org": me["org"], "namespace": me["namespace"], "title": "crash on start"}
    r = await past_rate_limit(
        lambda: _post(client, "tracker.duplicate_check", {**body, "as_of": then.isoformat()})
    )
    assert r.status_code == 200, r.text
    cov = r.json()["coverage"]
    assert cov["clock"] == "world" and cov["complete"] is False
    assert (cov["kinds"][0]["kind"], cov["kinds"][0]["level"]) == ("tracker", "identified")
    assert cov["todays"] == ["ranking", "vectors", "access", "title"]
    assert cov["gaps"] == [{"kind": "tracker", "reason": "todays", "count": None}]
    for now in ({}, {"as_of": ""}):
        plain = await past_rate_limit(
            lambda now=now: _post(client, "tracker.duplicate_check", {**body, **now})
        )
        assert plain.status_code == 200, plain.text
        assert plain.json()["coverage"] is None
