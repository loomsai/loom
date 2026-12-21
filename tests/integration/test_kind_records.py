"""hypothesis.record and requirement.record end to end.

A recorded hypothesis is searchable by its type and reads `open` until assessed. A status
its writer states labels it by its writer, and a re-record without a status keeps it;
`memory.record.write` cannot state one, and keeps the one its writer stated.
Two writers of one key keep two rows and two active records, each row labelled by its own
writer's status. A requirement recorded again writes its `depends_on` edge again with the
time it was first declared. An experiment row linked `refutes` to the key before any
hypothesis holds it labels the hypothesis refuted as soon as it is recorded, and one linked
after the record labels it at once; a later link outranks an older stated status.
A requirement's `depends_on` is watched: a revised upstream row is listed on the
requirement. While not every replica keeps the state of these kinds, both ops refuse
before writing anything.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL), under either storage
authority; the gate case calls the handler in the test process, against the server's
stores.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration.kinds_ops import record_hypothesis, record_requirement

pytestmark = pytest.mark.asyncio

AGENT = "a"
NAME = "warm cache"
KEY = "hyp:warm-cache"
CLAIM = "Warming the cache before a deploy halves the first-minute latency"
CRITERION = "the first-minute p50 latency stays within 5% of a cold deploy"


@pytest.fixture
async def agent(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Any]:
    from loom import Agent

    org, namespace = unique_org("kind-records"), f"kinds-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    async with Agent(
        org=org, namespace=namespace, agent=AGENT, base_url=control_plane_url, api_key=token
    ) as a:
        yield a


async def _hypothesis(agent: Any, **kw: Any) -> dict[str, Any]:
    return await record_hypothesis(
        agent, name=NAME, claim=CLAIM, refutation_criterion=CRITERION, **kw
    )


def _status(state: dict[str, Any]) -> tuple[str, str]:
    return state["status"], state["status_by"]


async def test_hypothesis_record_is_searchable_with_its_kind_state(agent: Any) -> None:
    out = await _hypothesis(agent)
    assert out["memory_key"] == KEY and out["status_set"] == []
    assert out["kind_state"] | {"kind": "hypothesis", "status": "open"} == out["kind_state"]
    hits: list[dict[str, Any]] = []

    async def _found() -> bool:
        nonlocal hits
        found = await agent.call(
            "memory.search", query="warming the cache before a deploy", memory_type="hypothesis"
        )
        hits = found["results"]
        return [h["memory_key"] for h in hits] == [KEY]

    await eventually(_found, max_wait=20.0, description=f"{KEY} searchable")
    assert hits[0]["kind_state"]["kind"] == "hypothesis"
    assert hits[0]["kind_state"]["status"] == "open"


async def test_a_stated_refuted_status_labels_it_refuted_by_its_writer(agent: Any) -> None:
    await _hypothesis(agent)
    out = await _hypothesis(agent, status="refuted")
    assert _status(out["kind_state"]) == ("refuted", "writer")
    assert [(s["memory_key"], s["status"], s["status_by"]) for s in out["status_set"]] == [
        (KEY, "refuted", "writer")
    ]
    got = await agent.call("memory.get", memory_key=KEY)
    assert _status(got["kind_state"]) == ("refuted", "writer")


async def test_a_re_record_without_status_keeps_refuted(agent: Any) -> None:
    await _hypothesis(agent, status="refuted")
    out = await _hypothesis(agent, rationale="measured on the staging fleet")
    assert out["superseded_prior"] is True and out["status_set"] == []
    assert _status(out["kind_state"]) == ("refuted", "writer")
    got = await agent.call("memory.get", memory_key=KEY)
    assert _status(got["kind_state"]) == ("refuted", "writer")
    assert "measured on the staging fleet" in got["value"]


async def test_memory_record_write_cannot_state_a_hypothesis_status(agent: Any) -> None:
    from loom.errors import ValidationError

    await _hypothesis(agent)
    fields = {"name": {"value": NAME}, "claim": {"value": CLAIM}}
    forged = {"stated_status": {"value": "supported"}, "stated_at": {"value": "2099-01-01"}}
    with pytest.raises(ValidationError) as e:
        await agent.call(
            "memory.record.write",
            schema_name="hypothesis",
            memory_key=KEY,
            agent=AGENT,
            fields=fields | forged,
        )
    assert e.value.status == 422
    assert (e.value.detail["reason"], e.value.detail["field"]) == (
        "field_not_allowed",
        "stated_status",
    )
    # The writer's next record states nothing it did not state through hypothesis.record.
    out = await _hypothesis(agent, rationale="a second look")
    assert out["status_set"] == [] and _status(out["kind_state"]) == ("open", "")


async def test_memory_record_write_keeps_the_writers_stated_status(agent: Any) -> None:
    await _hypothesis(agent, status="refuted")
    written = await agent.call(
        "memory.record.write",
        schema_name="hypothesis",
        memory_key=KEY,
        agent=AGENT,
        fields={"name": {"value": NAME}, "claim": {"value": CLAIM}},
    )
    assert written["superseded_record_id"]
    # Another writer's first record reads every writer's record at the key: the first
    # writer's row keeps the status its record still states.
    await _hypothesis(agent, user_id="u-2")
    got = await agent.call("memory.get", memory_key=KEY)
    assert _status(got["kind_state"]) == ("refuted", "writer")


async def test_two_identities_keep_their_own_stated_status(agent: Any) -> None:
    first = await _hypothesis(agent, status="refuted")
    second = await _hypothesis(agent, status="supported", user_id="u-2")
    assert first["memory_id"] != second["memory_id"]
    assert first["record_id"] != second["record_id"] and second["superseded_prior"] is False
    mine = await agent.call("memory.get", memory_key=KEY)
    theirs = await agent.call("memory.get", memory_key=KEY, user_id="u-2")
    assert _status(mine["kind_state"]) == ("refuted", "writer")
    assert _status(theirs["kind_state"]) == ("supported", "writer")
    # Recording again under the first identity restates its own record only.
    again = await _hypothesis(agent, rationale="the first writer's second look")
    assert again["superseded_prior"] is True
    assert _status(again["kind_state"]) == ("refuted", "writer")
    theirs = await agent.call("memory.get", memory_key=KEY, user_id="u-2")
    assert _status(theirs["kind_state"]) == ("supported", "writer")


async def test_requirement_record_depends_on_is_watched(agent: Any) -> None:
    fact = "deploy-window"
    await agent.call("memory.set", memory_key=fact, value="Deploys go out before noon.")
    out = await record_requirement(
        agent,
        name="warm before traffic",
        statement="The cache must be warm before the noon traffic peak",
        depends_on=[fact, "deploy-typo"],
        derived_from=[KEY],
    )
    key = out["memory_key"]
    assert key == "req:warm-before-traffic"
    # The derived_from keys are linked and checked as the depends_on keys are.
    assert out["depends_on_linked"] == [fact, "deploy-typo", KEY]
    assert out["depends_on_unknown"] == ["deploy-typo", KEY]
    assert out["watches_upstream"] is True and out["edges_written"] == 0
    assert out["kind_state"]["kind"] == "requirement"
    await asyncio.sleep(1.1)
    await agent.call("memory.set", memory_key=fact, value="Deploys moved to the afternoon.")
    changes: list[dict[str, Any]] = []

    async def _listed() -> bool:
        nonlocal changes
        changes = (await agent.call("memory.get", memory_key=key)).get("upstream_changes") or []
        return bool(changes)

    await eventually(_listed, max_wait=10.0, description=f"{fact} listed on {key}")
    assert [(c["key"], c["relation"], c["change"]) for c in changes] == [
        (fact, "depends_on", "revised")
    ]


def _edge(ch_client: Any, agent: Any, from_key: str, to_key: str) -> dict[str, Any]:
    """The stored `depends_on` edge from `from_key` to `to_key`, as FINAL reads it."""
    rows = ch_client.query(
        "SELECT created_at, declared_at FROM loom.operator_edges FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND from_key = {f:String}"
        " AND to_key = {t:String} AND relation = 'depends_on'",
        parameters={"org": agent.org, "ns": agent.namespace, "f": from_key, "t": to_key},
    ).named_results()
    (row,) = rows
    return dict(row)


async def test_a_requirement_recorded_again_keeps_its_depends_on_declaration(
    agent: Any, ch_client: Any
) -> None:
    fact = "deploy-window"
    await agent.call("memory.set", memory_key=fact, value="Deploys go out before noon.")
    fields = {"name": "warm before traffic", "statement": "The cache is warm by noon"}
    key = (await record_requirement(agent, **fields, depends_on=[fact]))["memory_key"]
    first = _edge(ch_client, agent, key, fact)
    assert first["declared_at"] is not None
    await asyncio.sleep(1.1)
    await record_requirement(agent, **fields, depends_on=[fact], rationale="the peak moved")
    again = _edge(ch_client, agent, key, fact)
    assert again["created_at"] > first["created_at"]
    assert again["declared_at"] == first["declared_at"]


async def test_a_hypothesis_recorded_after_its_refuting_experiment_reads_refuted(
    agent: Any,
) -> None:
    run = await _refuting_run(agent)
    out = await _hypothesis(agent)
    assert _status(out["kind_state"]) == ("refuted", run)
    assert [(s["memory_key"], s["status"], s["status_by"]) for s in out["status_set"]] == [
        (KEY, "refuted", run)
    ]
    got = await agent.call("memory.get", memory_key=KEY)
    assert _status(got["kind_state"]) == ("refuted", run)


async def _refuting_run(agent: Any) -> str:
    """An experiment row, linked `refutes` to the hypothesis key."""
    run = "exp:cache-run"
    await agent.call(
        "memory.set",
        memory_key=run,
        memory_type="experiment",
        value="Tried: warm the cache before the deploy\nResult: p50 latency unchanged",
    )
    linked = await agent.call("memory.link", from_key=run, to_key=KEY, relation="refutes")
    assert linked["linked"] is True
    return run


async def test_a_link_written_after_the_record_sets_the_status(agent: Any) -> None:
    await _hypothesis(agent)
    run = await _refuting_run(agent)
    got = await agent.call("memory.get", memory_key=KEY)
    assert _status(got["kind_state"]) == ("refuted", run)
    # A re-record without a status over the assessed row keeps it.
    out = await _hypothesis(agent, rationale="a second look")
    assert out["status_set"] == [] and _status(out["kind_state"]) == ("refuted", run)


async def test_a_link_written_after_a_stated_status_outranks_it(agent: Any) -> None:
    await _hypothesis(agent, status="supported")
    run = await _refuting_run(agent)
    got = await agent.call("memory.get", memory_key=KEY)
    assert _status(got["kind_state"]) == ("refuted", run)


async def test_the_gate_answers_503_before_the_migration(
    control_plane_url: str, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines
    from server.core.errors import OverloadedError
    from server.core.pg import enabled
    from server.memory.api.models_kinds import HypothesisRecordInput, RequirementRecordInput
    from server.memory.app.kind_records import (
        handle_hypothesis_record,
        handle_requirement_record,
    )

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        health = (await c.get("/v1/health")).json()
    if (health.get("storage_authority") == "postgres") != enabled():
        pytest.skip("the pytest process and the server differ in LOOM_STORAGE_AUTHORITY")

    async def not_at(_ch: Any, _migration: int) -> bool:
        return False

    monkeypatch.setattr(machines, "fleet_at", not_at)
    org, namespace = unique_org("kind-gate"), f"kinds-{uuid.uuid4().hex[:8]}"
    ident = {"org": org, "namespace": namespace, "agent": AGENT}
    async with _in_process.stores():
        with pytest.raises(OverloadedError) as hyp:
            await handle_hypothesis_record(HypothesisRecordInput(**ident, name=NAME, claim=CLAIM))
        with pytest.raises(OverloadedError) as req:
            await handle_requirement_record(
                RequirementRecordInput(**ident, name=NAME, statement=CLAIM)
            )
    for refused in (hyp.value, req.value):
        assert refused.status_code == 503 and refused.extra["retry_after_s"] == 30
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        listed = await c.post(
            "/v1/memory.list",
            json={**ident, "limit": 10},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert listed.status_code == 200, listed.text
    assert listed.json()["entries"] == []
