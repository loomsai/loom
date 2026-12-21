"""The SQL twins of a row's kind state, run in ClickHouse over the cases the Python twins
are checked against (`tests/unit/kinds_rows.TAG_CASES`): a statement that filters or
reports by state answers as the served `kind_state` reads it.

The upstream reads that take a version's state from them: `ladder_versions` reads each
kind version's state with a second statement, only for a key with a requirement,
hypothesis or experiment version or a decision version carrying `memory.set_aside`'s
trace mark (a set-aside or a restore wrote it), and never for a caller that turns the
states off; `changed_upstreams` lists a refuted or set-aside key whose state began after
its time or before its declaration, and a key whose such state ended after its time, in a
namespace whose gate read (`holds_state_rows`) found kind rows, which reads no granule of a
namespace without them.

Skips without LOOM_CH_HOST; the cases seeded through the record ops skip without
LOOM_BASE_URL too.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.ch import query_tag
from server.memory.domain import record_kinds
from tests.integration._resources import unique_org
from tests.integration.kinds_ops import (
    KindsNamespace,
    kinds_namespace,
    record_experiment,
    record_hypothesis,
    record_requirement,
    set_aside,
)
from tests.unit.kinds_rows import TAG_CASES

pytestmark = pytest.mark.asyncio

_ROW = "(SELECT {mt:String} AS memory_type, {tags:Array(String)} AS tags)"
HYP = "hyp:ledger-latency"
DECISION = {
    "agent": "a",
    "category": "storage",
    "scenario": "which store the ledger writes go to",
    "reasoning": "Row locks keep the first-minute latency low.",
    "outcome": "Ledger writes take a row lock first.",
}
# `loom.memory`'s index granularity, and the granules one block of its skip indexes holds.
GRANULE = 128
SKIP_BLOCK = 4 * GRANULE


@pytest.fixture
async def ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


async def _read(ch: Any, expression: str, memory_type: str, tags: list[str]) -> Any:
    row = await ch.query_one(
        f"SELECT {expression} AS v FROM {_ROW}", params={"mt": memory_type, "tags": tags}
    )
    assert row is not None
    return row["v"]


@pytest.mark.parametrize(("memory_type", "tags", "state", "cause"), TAG_CASES)
async def test_state_sql_matches_python_on_every_case(
    ch: Any, memory_type: str, tags: list[str], state: str, cause: str
) -> None:
    assert record_kinds.state_value(memory_type, tags) == state
    assert await _read(ch, record_kinds.state_sql(), memory_type, tags) == state


@pytest.mark.parametrize(("memory_type", "tags", "state", "cause"), TAG_CASES)
async def test_cause_sql_matches_python_on_every_case(
    ch: Any, memory_type: str, tags: list[str], state: str, cause: str
) -> None:
    assert record_kinds.cause_value(memory_type, tags) == cause
    assert await _read(ch, record_kinds.cause_sql(), memory_type, tags) == cause


async def test_not_current_sql_is_state_sql_not_empty(ch: Any) -> None:
    for memory_type, tags, state, _ in TAG_CASES:
        current = await _read(ch, record_kinds.NOT_CURRENT_SQL, memory_type, tags)
        assert bool(current) is (state != ""), (memory_type, tags)


async def test_an_aliased_twin_reads_the_aliased_row(ch: Any) -> None:
    memory_type, tags, state, cause = TAG_CASES[4]
    row = await ch.query_one(
        f"SELECT {record_kinds.state_sql('m')} AS s, {record_kinds.cause_sql('m')} AS c "
        f"FROM {_ROW} AS m",
        params={"mt": memory_type, "tags": tags},
    )
    assert row == {"s": state, "c": cause}


@pytest.fixture
async def ns(control_plane_url: str, mint_test_token: Any, ch: Any) -> AsyncIterator[Any]:
    async with kinds_namespace(control_plane_url, mint_test_token, "state-reads") as kinds:
        yield kinds


async def _ladder(ns: KindsNamespace, keys: list[str], **kw: Any) -> tuple[dict[str, Any], int]:
    """`ladder_versions` of `keys` in `ns`, and the statements it ran on the history."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.upstream_reads import ladder_versions

    run = f"it.kind_states.{uuid.uuid4().hex[:8]}"
    with query_tag(run):
        versions, _ = await ladder_versions(ns.org, ns.namespace, keys, scope=WHOLE_NAMESPACE, **kw)
    return versions, len(await _logged(run))


async def _logged(run: str) -> list[dict[str, Any]]:
    """The finished statements tagged `run`, each with what it selected and read."""
    from server.core.ch import get_client

    ch = get_client()
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT read_rows, ProfileEvents['SelectedMarks'] AS marks,
               ProfileEvents['SelectedParts'] AS parts
        FROM system.query_log
        WHERE type = 'QueryFinish' AND event_date >= yesterday()
          AND startsWith(log_comment, {run:String})
        """,
        params={"run": run},
    )
    return rows


async def _version_tags(ns: KindsNamespace, key: str) -> dict[tuple[str, int], tuple[str, Any]]:
    from server.core.ch import get_client

    rows = await get_client().query_all(
        "SELECT toString(memory_id) AS id, version, toString(memory_type) AS mt, tags"
        " FROM loom.memory_versions FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {k:String}",
        params={"org": ns.org, "ns": ns.namespace, "k": key},
    )
    return {(r["id"], int(r["version"])): (r["mt"], list(r["tags"])) for r in rows}


async def _decision(ns: KindsNamespace) -> str:
    out: dict[str, Any] = await ns.agent.call("decision.record", DECISION)
    return str(out["memory_key"])


async def test_the_version_states_match_the_twins(ns: KindsNamespace) -> None:
    agent = ns.agent
    await record_hypothesis(agent, memory_key=HYP, name="ledger latency", claim="Locks help.")
    await record_experiment(
        agent,
        name="latency run",
        tried="Ran the ledger writes with row locks.",
        result="The p50 latency doubled.",
        tests=[{"key": HYP, "outcome": "refutes"}],
    )
    req = (await record_requirement(agent, name="ledger p50", statement="p50 under 20 ms."))[
        "memory_key"
    ]
    await set_aside(agent, req, "constraint", note="the contract changed")
    decision = await _decision(ns)
    await set_aside(agent, decision, "premise", note=HYP)
    versions, statements = await _ladder(ns, [HYP, req, decision])
    assert statements == 2
    heads = {}
    for key in (HYP, req, decision):
        tags = await _version_tags(ns, key)
        assert versions[key] and len(versions[key]) == len(tags)
        for v in versions[key]:
            memory_type, held = tags[(v.memory_id, v.version)]
            assert v.state == record_kinds.state_value(memory_type, held), (key, v)
            assert v.state_cause == record_kinds.cause_value(memory_type, held), (key, v)
        heads[key] = versions[key][0].state
    assert heads == {HYP: "refuted", req: "set_aside", decision: "set_aside"}


async def test_ladder_versions_without_states_runs_no_follow_up(ns: KindsNamespace) -> None:
    # A caller that reads no state, or reads the states it needs beside the ladder.
    agent = ns.agent
    await record_hypothesis(agent, memory_key=HYP, name="ledger latency", claim="Locks help.")
    req = (await record_requirement(agent, name="ledger p50", statement="p50 under 20 ms."))[
        "memory_key"
    ]
    await set_aside(agent, req, "constraint", note="the contract changed")
    versions, statements = await _ladder(ns, [HYP, req], states=False)
    assert statements == 1
    assert versions[HYP] and versions[req]
    assert {v.state for key in (HYP, req) for v in versions[key]} == {""}


async def test_ladder_versions_runs_no_follow_up_without_a_kind_version(
    ns: KindsNamespace,
) -> None:
    await ns.set("facts/ledger", "The ledger uses row locks.", "semantic")
    await ns.set("facts/ledger", "The ledger uses advisory locks.", "semantic")
    versions, statements = await _ladder(ns, ["facts/ledger", "facts/none"])
    assert statements == 1
    assert [v.state for v in versions["facts/ledger"]] == ["", ""]
    assert versions["facts/none"] == []


async def test_ladder_versions_runs_no_follow_up_for_a_decision_never_set_aside(
    ns: KindsNamespace,
) -> None:
    decision = await _decision(ns)
    versions, statements = await _ladder(ns, [decision])
    assert statements == 1 and versions[decision]
    assert {v.state for v in versions[decision]} == {""}


async def test_a_set_aside_decision_runs_the_follow_up_and_reads_set_aside(
    ns: KindsNamespace,
) -> None:
    decision = await _decision(ns)
    await set_aside(ns.agent, decision, "priority")
    versions, statements = await _ladder(ns, [decision])
    assert statements == 2
    head = versions[decision][0]
    assert (head.state, head.state_cause) == ("set_aside", "priority\n")


async def test_a_restored_set_aside_decision_runs_the_follow_up_and_reads_set_aside(
    ns: KindsNamespace, control_plane_url: str, mint_test_token: Any
) -> None:
    # Restored into a new namespace, the decision lands over no head: only the restored
    # version's own trace mark tells the ladder to read its state.
    from server.core.ch import get_client
    from server.memory.domain.delete_marks import SET_ASIDE_TRACE
    from tests.integration.test_copy_rule_preview import ok

    decision = await _decision(ns)
    await set_aside(ns.agent, decision, "priority")
    token = mint_test_token(org=ns.org, namespaces=["*"], roles=["admin", "org_admin"])
    snapshot = ok(
        control_plane_url, token, "namespace.snapshot", {"org": ns.org, "namespace": ns.namespace}
    )
    target = KindsNamespace(ns.agent, ns.org, f"{ns.namespace}-restored")
    restore = {"org": ns.org, "target_namespace": target.namespace, "payload": snapshot}
    assert ok(control_plane_url, token, "namespace.restore", restore)["restored"] is True
    rows = await get_client().query_all(
        "SELECT source_trace FROM loom.memory_versions FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {k:String}",
        params={"org": ns.org, "ns": target.namespace, "k": decision},
    )
    assert [str(r["source_trace"]).startswith(SET_ASIDE_TRACE) for r in rows] == [True]
    versions, statements = await _ladder(target, [decision])
    assert statements == 2
    head = versions[decision][0]
    assert (head.state, head.state_cause) == ("set_aside", "priority\n")


async def test_a_set_aside_decision_written_again_is_still_listed(ns: KindsNamespace) -> None:
    from server.core.ch import get_client
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.delete_marks import SET_ASIDE_TRACE
    from server.memory.store.upstream_reads import changed_upstreams, holds_state_rows

    decision = await _decision(ns)
    await set_aside(ns.agent, decision, "priority")
    await ns.call("memory.update", memory_key=decision, importance=0.9)
    head = await get_client().query_one(
        "SELECT source_trace, tags FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {k:String}",
        params={"org": ns.org, "ns": ns.namespace, "k": decision},
    )
    assert head is not None and not str(head["source_trace"]).startswith(SET_ASIDE_TRACE)
    assert "set-aside:priority" in head["tags"]
    # A time after every write, as `since` and as the declaration of an edge into it: only
    # the state leg can list the key.
    later = datetime.now(UTC) + timedelta(seconds=5)
    assert await holds_state_rows(ns.org, ns.namespace, scope=WHOLE_NAMESPACE)
    listed = await changed_upstreams(
        ns.org,
        ns.namespace,
        {decision: later},
        scope=WHOLE_NAMESPACE,
        limit=10,
        states=True,
        declared={decision: later},
    )
    assert [key for key, _ in listed] == [decision]
    # Without the declaration, or without the state leg, nothing lists it.
    for states, declared in ((True, {}), (False, {decision: later})):
        assert (
            await changed_upstreams(
                ns.org,
                ns.namespace,
                {decision: later},
                scope=WHOLE_NAMESPACE,
                limit=10,
                states=states,
                declared=declared,
            )
            == []
        )


async def test_a_returned_hypothesis_is_listed_once_its_run_ended(ns: KindsNamespace) -> None:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.upstream_reads import changed_upstreams

    agent = ns.agent
    await record_hypothesis(agent, memory_key=HYP, name="ledger latency", claim="Locks help.")
    tried = "Ran the ledger writes with row locks."
    await record_experiment(
        agent, name="latency run", tried=tried, tests=[{"key": HYP, "outcome": "refutes"}]
    )
    # A time a second after the refutation and a second before the return.
    await asyncio.sleep(1.1)
    between = datetime.now(UTC)
    await asyncio.sleep(1.1)
    await record_experiment(
        agent, name="latency rerun", tried=tried, tests=[{"key": HYP, "outcome": "supports"}]
    )

    async def listed(since: datetime, *, states: bool = True) -> list[tuple[str, datetime]]:
        return await changed_upstreams(
            ns.org, ns.namespace, {HYP: since}, scope=WHOLE_NAMESPACE, limit=10, states=states
        )

    # The head holds no state; the run that ended after `between` lists the key, at its end.
    [(key, ended)] = await listed(between)
    assert key == HYP and between < ended < datetime.now(UTC)
    # A run that ended before the key's time lists nothing, nor does the claim leg alone.
    assert await listed(datetime.now(UTC) + timedelta(seconds=5)) == []
    assert await listed(between, states=False) == []


async def _insert(
    ch: Any, org: str, namespace: str, rows: int, memory_type: str, tags: str
) -> None:
    """`rows` rows `k/<n>` of `memory_type` holding `tags`, written straight to the table."""
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, value,
             version, tags)
        SELECT {{org:String}}, {{ns:String}}, 'a', '-', '-',
               concat('k/', leftPad(toString(number), 6, '0')), {{mt:String}},
               concat('row ', toString(number)),
               toUInt64(toUnixTimestamp64Nano(now64(9))) + number, {tags}
        FROM numbers({rows})
        """,
        params={"org": org, "ns": namespace, "mt": memory_type},
    )


async def test_the_state_gate_reads_no_granule_without_kind_rows(ch: Any) -> None:
    """Fails when the read of whether a namespace holds kind rows reads the granules of one
    that holds none: each leg's skip index leaves at most the blocks it shares with other
    rows at either end of the namespace's range in each part."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.upstream_reads import holds_state_rows

    org, namespace, rows = unique_org("state-leg"), f"facts-{uuid.uuid4().hex[:6]}", 20_000
    await _insert(ch, org, namespace, rows, "semantic", "['set-aside-note:none']")
    run = f"it.state_leg.{uuid.uuid4().hex[:8]}"
    with query_tag(run):
        held = await holds_state_rows(org, namespace, scope=WHOLE_NAMESPACE, ch=ch)
    assert held is False
    (read,) = await _logged(run)
    assert read["read_rows"] <= 2 * SKIP_BLOCK * max(read["parts"], 1) < rows, read


async def test_the_state_gate_finds_each_kind_of_state_row(ch: Any) -> None:
    """A requirement, hypothesis or experiment row, or a decision set aside, opens the
    state leg; a decision never set aside does not."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.upstream_reads import holds_state_rows

    org = unique_org("state-gate")
    cases = [
        ("hypothesis", "[]", True),
        ("experiment", "[]", True),
        ("requirement", "[]", True),
        ("decision", "['decision', 'set-aside:premise']", True),
        ("decision", "['decision', 'decision:proposed']", False),
    ]
    for i, (memory_type, tags, held) in enumerate(cases):
        namespace = f"gate-{i}-{uuid.uuid4().hex[:6]}"
        await _insert(ch, org, namespace, 3, memory_type, tags)
        found = await holds_state_rows(org, namespace, scope=WHOLE_NAMESPACE, ch=ch)
        assert found is held, (memory_type, tags)


async def test_a_refuted_upstream_without_new_edges_is_not_rescanned(ch: Any) -> None:
    """2,500 refuted hypotheses whose edges were written again after the refutation, and
    one more that another person's edge reaches after its refutation: only that key is
    listed."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.upstream_reads import changed_upstreams

    org, namespace, rows = unique_org("state-rescan"), f"kinds-{uuid.uuid4().hex[:6]}", 2_501
    await _insert(
        ch,
        org,
        namespace,
        rows,
        "hypothesis",
        "['kind-status:refuted', 'kind-status-by:exp:ledger-run']",
    )
    keys = [f"k/{n:06d}" for n in range(rows)]
    after = datetime.now(UTC) + timedelta(seconds=5)
    late = keys[-1]
    listed = await changed_upstreams(
        org,
        namespace,
        dict.fromkeys(keys, after),
        scope=WHOLE_NAMESPACE,
        limit=100,
        states=True,
        declared={late: after},
        ch=ch,
    )
    assert [key for key, _ in listed] == [late]
