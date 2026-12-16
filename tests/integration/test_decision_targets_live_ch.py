"""A decision key's state, digests and version, and the delta reads of a namespace's
decision keys, against a live ClickHouse (`server.memory.app.decision_targets`).

The ordinal moves once per decision.record or decision.outcome write; the claims digest
moves with the claims and the outcome digest with the recorded outcome; a tag edit, a pin
and a verification move neither. conflicts.resolve reads as a supersede naming its
successor. A decision row in a read scope is live as the upstream rule reads it, so a
namespace hint names only a namespace holding a live decision, and a reader sees a
decision whose row and record lie in its scope. `changed_since` answers the decision keys
whose rows or records changed, oldest first, cut on one frontier that a batch of one
version cannot trap; `lapsed_since` the keys whose live rows lapse in a window, with no
write at the lapse.

Handlers run in-process; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "decisions"
AGENT = "claude-code"


@pytest.fixture
async def org() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core.ch import get_client

    await get_client().connect()
    return unique_org("dtargets")


async def _record(org: str, scenario: str, outcome: str = "Blue-green", **kw: Any) -> str:
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    out = await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=kw.pop("namespace", NS),
            agent=kw.pop("agent", AGENT),
            category="deploy",
            scenario=scenario,
            reasoning="A failed release rolls back in seconds.",
            outcome=outcome,
            alternatives=["canary — rejected: no traffic split yet"],
            **kw,
        )
    )
    return out.memory_key


async def _row(org: str, key: str, user_id: str = "-", namespace: str = NS) -> dict[str, Any]:
    from server.core.ch import get_client

    row = await get_client().query_one(
        "SELECT toString(memory_id) AS id, value, tags, memory_type, actor FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " AND user_id = {uid:String}",
        params={"org": org, "ns": namespace, "key": key, "uid": user_id},
    )
    assert row is not None, key
    return row


async def _state(org: str, key: str) -> Any:
    from server.memory.app.decision_targets import key_states

    return (await key_states(org, NS, [key]))[key]


async def _set_columns(org: str, key: str, *, namespace: str = NS, **columns: Any) -> None:
    """A new version of the key's row with `columns` set, as a write carrying every other
    column forward does."""
    from server.memory.store import lifecycle

    row = await _row(org, key, namespace=namespace)
    assert await lifecycle.write_versions_by_ids(
        org, [row["id"]], lambda _: columns, namespace=namespace
    )


async def _anonymize(org: str, key: str, namespace: str = NS) -> None:
    """The expiry sweep turns the key's row into its anonymized shell."""
    from server.memory.app import expiry

    await _set_columns(
        org, key, namespace=namespace, expires_at=_second(-60), on_expire="anonymize"
    )
    swept = await expiry.run_pass(expiry.ExpiryConfig(org_filter=org, namespace_filter=namespace))
    assert swept.anonymized == 1


async def test_ordinal_moves_per_record_and_digests_follow_claims(org: str) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app.decision import handle_decision_outcome

    scenario = f"How releases roll out {uuid.uuid4().hex[:6]}"
    key = await _record(org, scenario)
    first = await _state(org, key)
    assert (first.exists, first.live, first.ordinal, first.stage) == (True, True, 1, "decided")
    assert (first.departure, first.team_live, first.last_user_id) == (None, True, "-")
    await _record(org, scenario)
    same = await _state(org, key)
    assert (same.ordinal, same.claims, same.outcome) == (2, first.claims, first.outcome)
    await _record(org, scenario, outcome="Canary behind the proxy")
    revised = await _state(org, key)
    assert revised.ordinal == 3 and revised.claims != first.claims
    assert revised.outcome == first.outcome
    await handle_decision_outcome(
        DecisionOutcomeInput(
            org=org, namespace=NS, memory_key=key, realized_outcome="Shipped", success=True
        )
    )
    done = await _state(org, key)
    assert (done.ordinal, done.claims, done.success) == (4, revised.claims, True)
    assert done.outcome != revised.outcome
    assert done.fingerprint != revised.fingerprint
    assert done.changed_at is not None and done.changed_at.tzinfo is None


async def test_tags_pin_and_verification_move_no_digest(org: str) -> None:
    from server.memory.api.models_crud import (
        MemorySetInput,
        MemoryUpdateByIdInput,
        MemoryVerifyInput,
    )
    from server.memory.app.handlers import handle_memory_pin
    from server.memory.app.update import handle_memory_update_by_id
    from server.memory.app.verify import handle_memory_verify

    key = await _record(org, f"How hotfixes roll out {uuid.uuid4().hex[:6]}")
    before = await _state(org, key)
    row = await _row(org, key)
    await handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=org, memory_id=row["id"], tags=[*row["tags"], "release"])
    )
    row = await _row(org, key)
    await handle_memory_pin(
        MemorySetInput(
            org=org,
            namespace=NS,
            agent=AGENT,
            memory_key=key,
            memory_type=row["memory_type"],
            value=json.loads(row["value"]),
            tags=list(row["tags"]),
        )
    )
    verified = await handle_memory_verify(
        MemoryVerifyInput(org=org, memory_id=row["id"], actor="process:you")
    )
    assert verified.found
    after = await _state(org, key)
    assert (after.ordinal, after.claims, after.outcome) == (
        before.ordinal,
        before.claims,
        before.outcome,
    )
    assert after.live and after.fingerprint != before.fingerprint


async def test_conflicts_resolve_reads_superseded_with_its_successor(org: str) -> None:
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.app.conflicts_ops import handle_conflicts_resolve
    from server.memory.store import lifecycle

    tag = uuid.uuid4().hex[:6]
    old = await _record(org, f"Where the ledger lives {tag}", outcome="One Postgres")
    new = await _record(org, f"Where the ledger is stored {tag}", outcome="ClickHouse")
    ids = {k: (await _row(org, k))["id"] for k in (old, new)}
    peers = {ids[old]: ids[new], ids[new]: ids[old]}
    await lifecycle.write_versions_by_ids(
        org,
        list(peers),
        lambda r: {"status": "conflicted", "conflict_with": [peers[str(r.memory_id)]]},
        namespace=NS,
    )
    out = await handle_conflicts_resolve(
        ConflictsResolveInput(
            org=org, namespace=NS, memory_id=ids[new], decision="revise", reason="moved"
        )
    )
    assert out.resolved
    gone = await _state(org, old)
    assert (gone.live, gone.departure, gone.successor_key) == (False, "superseded", new)
    assert gone.last_user_id == "-" and not gone.team_live
    assert (await _state(org, new)).live


async def test_changed_since_reads_rows_and_records_oldest_first(org: str) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput, MemorySetInput
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app.decision import handle_decision_outcome
    from server.memory.app.decision_targets import changed_since
    from server.memory.app.handlers import handle_memory_delete
    from server.memory.app.write import handle_memory_set
    from server.memory.domain.upstream import ChangeCursor
    from server.memory.store.rows import next_version

    tag = uuid.uuid4().hex[:6]
    d2 = await _record(org, f"Which queue carries events {tag}")
    d3 = await _record(org, f"How often the index rebuilds {tag}")
    fact = MemorySetInput(org=org, namespace=NS, agent=AGENT, memory_key="fact/region", value="eu")
    await handle_memory_set(fact)
    cursor = ChangeCursor(next_version())
    d1 = await _record(org, f"Which region serves reads {tag}")
    await handle_memory_delete(MemoryDeleteInput(org=org, namespace=NS, agent=AGENT, memory_key=d2))
    await handle_decision_outcome(
        DecisionOutcomeInput(org=org, namespace=NS, memory_key=d3, realized_outcome="Nightly")
    )
    await handle_memory_set(fact.model_copy(update={"value": "us"}))
    found = await changed_since(org, NS, cursor, limit=100)
    assert [k for k, _ in found.changes] == [d1, d2, d3] and found.frontier is None
    versions = [v for _, v in found.changes]
    assert versions == sorted(versions) and versions[0] > cursor.version
    first = await changed_since(org, NS, cursor, limit=2)
    assert first.changes == found.changes[:2]
    assert first.frontier is not None
    rest = await changed_since(org, NS, first.frontier, limit=2)
    assert rest.changes == found.changes[2:]


async def test_changed_since_does_not_skip_rows_past_a_cut_record_read(
    org: str, ch_client: Any
) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.decision_targets import changed_since
    from server.memory.app.handlers import handle_memory_delete
    from server.memory.domain.upstream import ChangeCursor
    from server.memory.store.rows import next_version

    d9 = await _record(org, f"Who owns the pager {uuid.uuid4().hex[:6]}")
    cursor = ChangeCursor(next_version())
    # One insert stamps every row with one version, as the `now64(9)` default does.
    batch = sorted(f"decision:{uuid.uuid4().hex[:16]}" for _ in range(3))
    stamp = next_version()
    ch_client.insert(
        "loom.memory_record_versions",
        [
            [str(uuid.uuid4()), org, NS, str(uuid.uuid4()), "decision", key, "{}", stamp]
            for key in batch
        ],
        column_names=[
            "record_id",
            "org",
            "namespace",
            "schema_id",
            "schema_name",
            "memory_key",
            "record_json",
            "version",
        ],
    )
    await handle_memory_delete(MemoryDeleteInput(org=org, namespace=NS, agent=AGENT, memory_key=d9))
    first = await changed_since(org, NS, cursor, limit=2)
    assert first.changes == [(batch[0], stamp), (batch[1], stamp)]
    assert first.frontier == ChangeCursor(stamp, batch[1])
    second = await changed_since(org, NS, first.frontier, limit=2)
    assert [k for k, _ in second.changes] == [batch[2], d9]


async def test_active_records_carry_their_writer(org: str) -> None:
    from server.memory.store import records

    scenario = f"Which runner builds images {uuid.uuid4().hex[:6]}"
    key = await _record(org, scenario, agent="a")
    await _record(org, scenario, agent="b", user_id="B")
    active = await records.active_decision_records(org, NS, [key])
    assert [r.identity for r in active] == [("b", "B", "-")]
    history = (await records.decision_record_history(org, NS, [key]))[key]
    assert (history.ordinal, history.newest_user_id, history.newest_session_id) == (2, "B", "-")


def _second(minutes: int) -> datetime:
    """A lapse time, to the second, `minutes` from now."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    return now + timedelta(minutes=minutes)


async def test_a_scoped_row_is_live_as_the_upstream_rule_reads_it(org: str) -> None:
    from server.core.datetimes import utc_now
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app import upstream
    from server.memory.app.handlers import handle_memory_delete
    from server.memory.domain.upstream import alive
    from server.memory.store import records

    tag = uuid.uuid4().hex[:6]
    names = ("live", "ended", "expired", "demoted", "deleted", "anonymized")
    keys = {name: await _record(org, f"How the {name} rollout runs {tag}") for name in names}
    # The sweep runs first, while no other row's expiry has passed: the expired row stays
    # unswept, its expiry passed with no write.
    await _anonymize(org, keys["anonymized"])
    await _set_columns(org, keys["ended"], valid_to=_second(-60))
    await _set_columns(org, keys["expired"], expires_at=_second(-60))
    await _set_columns(org, keys["demoted"], expires_at=_second(-60), on_expire="demote")
    await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=NS, agent=AGENT, memory_key=keys["deleted"])
    )
    wanted = list(keys.values())
    scoped = await records.decision_rows_in_scope(org, NS, wanted, scope=WHOLE_NAMESPACE)
    read = await upstream.read_keys(org, NS, wanted, scope=WHOLE_NAMESPACE)
    now = utc_now()
    live: dict[str, bool] = {}
    for name, key in keys.items():
        (row,) = scoped[key]
        (versions,) = upstream.key_rows(read, key).values()
        assert row.live == alive(versions[-1], now), name
        live[name] = row.live
    assert live == {
        "live": True,
        "ended": False,
        "expired": False,
        "demoted": True,
        "deleted": False,
        "anonymized": False,
    }


async def test_namespace_hints_name_only_a_namespace_holding_a_live_decision(org: str) -> None:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app.decision_targets import namespace_hints
    from server.memory.store import records

    scenario = f"Which region serves writes {uuid.uuid4().hex[:6]}"
    key = await _record(org, scenario)
    for ns in ("hint-anonymized", "hint-expired", "hint-live"):
        assert await _record(org, scenario, namespace=ns) == key
    await _set_columns(org, key, namespace="hint-expired", expires_at=_second(-60))
    await _anonymize(org, key, namespace="hint-anonymized")
    # Each namespace still holds the decision's active record.
    assert await records.namespaces_holding(org, key, limit=10) == [
        NS,
        "hint-anonymized",
        "hint-expired",
        "hint-live",
    ]
    assert await records.namespaces_holding(org, key, limit=2) == [NS, "hint-anonymized"]

    async def reads(ns: str) -> bool:
        return True

    found = await namespace_hints(org, [key], home_ns=NS, may_read_ns=reads, scope=WHOLE_NAMESPACE)
    assert found == {key: ("hint-live",)}


async def test_reader_view_reads_a_decision_inside_the_readers_own_scope(org: str) -> None:
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.app.decision_targets import ReaderView, reader_view

    tag = uuid.uuid4().hex[:6]
    mine = await _record(org, f"Which cache A builds with {tag}", user_id="A")
    team = await _record(org, f"Which cache the team builds with {tag}")
    refs = [(NS, mine), (NS, team)]
    own_a = ReadFilters(scope="own_user", user_id="A", session_id=None)
    seen = await reader_view(org, refs, scope=own_a)
    row = await _row(org, mine, user_id="A")
    assert (seen[(NS, mine)].readable, seen[(NS, mine)].scenario) == (
        True,
        f"Which cache A builds with {tag}",
    )
    assert (seen[(NS, mine)].stage, seen[(NS, mine)].writer) == ("decided", row["actor"])
    # A team row lies outside a user's own scope, and A's row outside B's.
    assert seen[(NS, team)] == ReaderView(False)
    own_b = ReadFilters(scope="own_user", user_id="B", session_id=None)
    assert await reader_view(org, refs, scope=own_b) == dict.fromkeys(refs, ReaderView(False))


async def test_lapses_since_reads_a_passed_valid_to_with_no_write(org: str) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.decision_targets import lapsed_since
    from server.memory.app.write import handle_memory_set
    from server.memory.domain.upstream import LapseCursor

    tag = uuid.uuid4().hex[:6]
    t1, t2, t3 = _second(60), _second(120), _second(180)
    d1 = await _record(org, f"When the freeze ends {tag}")
    d2 = await _record(org, f"Which build cache is used {tag}")
    d3 = await _record(org, f"How long logs are kept {tag}")
    await _set_columns(org, d1, valid_to=t1)
    await _set_columns(org, d2, invalid_at=t2)
    await _set_columns(org, d3, expires_at=t3)
    # An expiry that demotes keeps the row served: neither in the window nor ahead of it.
    for n, at in ((1, t1), (2, t3 - timedelta(minutes=10))):
        demoted = await _record(org, f"Pager rotation {n} {tag}")
        await _set_columns(org, demoted, expires_at=at, on_expire="demote")
    await handle_memory_set(
        MemorySetInput(org=org, namespace=NS, agent=AGENT, memory_key="fact/freeze", value="on")
    )
    await _set_columns(org, "fact/freeze", valid_to=t1)
    cursor, until = LapseCursor(_second(0)), t2 + timedelta(minutes=30)
    found = await lapsed_since(org, NS, cursor, until=until, limit=10)
    assert found.keys == [(d1, t1), (d2, t2)]
    assert (found.frontier, found.ahead) == (None, t3)
    cut = await lapsed_since(org, NS, cursor, until=until, limit=1)
    assert (cut.keys, cut.frontier, cut.ahead) == ([(d1, t1)], LapseCursor(t1, d1), None)
    rest = await lapsed_since(org, NS, LapseCursor(t1, d1), until=until, limit=1)
    assert rest.keys == [(d2, t2)]


async def test_lapses_since_resumes_inside_one_second(org: str) -> None:
    from server.memory.app.decision_targets import lapsed_since
    from server.memory.domain.upstream import LapseCursor

    tag = uuid.uuid4().hex[:6]
    t = _second(90)
    keys = sorted([await _record(org, f"Release train {n} {tag}") for n in range(3)])
    for key in keys:
        await _set_columns(org, key, valid_to=t)
    until = t + timedelta(minutes=1)
    first = await lapsed_since(org, NS, LapseCursor(_second(0)), until=until, limit=2)
    assert first.keys == [(keys[0], t), (keys[1], t)]
    assert first.frontier == LapseCursor(t, keys[1])
    rest = await lapsed_since(org, NS, LapseCursor(t, keys[1]), until=until, limit=2)
    assert (rest.keys, rest.frontier, rest.ahead) == ([(keys[2], t)], None, None)
    assert (await lapsed_since(org, NS, first.frontier, until=until, limit=0)).frontier == (
        first.frontier
    )
