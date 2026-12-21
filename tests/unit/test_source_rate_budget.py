"""A source's declared upstream rate (`rate_budget`): a namespace administrator sets and
clears it on add and update, a connected source's its owner alone, it is checked against
the kind's method classes, the lowest rate and the longest burst, a crawl source and a
worker registration take none, a source assigned to a worker keeps it in its sync
detail, and the draws run at it (`source_draw.declared_of`)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.clients import slack
from server.core.errors import LoomServerError
from server.core.upstream_budget import Declared
from server.knowledge.api.models_sources import (
    KnowledgeSourceRateBudget,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_draw
from server.knowledge.app import sources as app
from server.knowledge.domain import rate_budget
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import decode_assigned_source
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from tests.unit import test_assigned_source as assigned
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

KEY = (ORG, NS, "design-decks")
TWO = {"declared_rps": 2.0, "burst": 4.0}


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _refused(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value


def _not_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(app.authz, "row_in_scope", no)


def _added(fake: _Store, **kw: Any) -> KnowledgeSource:
    asyncio.run(app.handle_knowledge_source_add(_add(**kw)))
    return fake.rows[KEY]


# ---- a source Loom reads with its own client ----


def test_add_stores_the_declared_rate_and_the_draws_run_at_it(fake: _Store) -> None:
    src = _added(fake, rate_budget=TWO)
    assert src.rate_budget == TWO
    assert source_draw.declared_of(src) == {"default": Declared(2.0, 4.0)}
    asyncio.run(app.handle_knowledge_source_add(_add(name="plain")))
    assert fake.rows[(ORG, NS, "plain")].rate_budget == {}


def test_update_sets_and_clears_it_and_the_same_value_writes_nothing(fake: _Store) -> None:
    _added(fake)
    out = asyncio.run(app.handle_knowledge_source_update(_update(rate_budget=TWO)))
    assert out.name == "design-decks" and fake.rows[KEY].rate_budget == TWO
    written = fake.rows[KEY]
    asyncio.run(app.handle_knowledge_source_update(_update(rate_budget=TWO)))
    assert fake.rows[KEY] is written
    asyncio.run(app.handle_knowledge_source_update(_update(rate_budget={})))
    assert fake.rows[KEY].rate_budget == {}
    assert source_draw.declared_of(fake.rows[KEY]) == {}


def test_the_row_holds_the_key_only_when_set() -> None:
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="design-decks",
        kind="gdrive",
        source_id="s1",
        rate_budget={"declared_rps": 0.5, "classes": {"default": 1.0}},
    )
    columns = store._raw_columns(src)
    assert json.loads(columns["options_json"]) == {"rate_budget": src.rate_budget}
    row = {"org": ORG, "namespace": NS, "name": "design-decks", "source_id": "s1", **columns}
    assert store._source(row).rate_budget == src.rate_budget
    plain = dataclasses.replace(src, rate_budget={})
    assert json.loads(store._raw_columns(plain)["options_json"]) == {}
    # A stored value that does not read back is no declared rate.
    unread = {**row, "options_json": json.dumps({"rate_budget": {"declared_rps": -1}})}
    assert store._source(unread).rate_budget == {}


def test_beside_another_change_it_is_refused(fake: _Store) -> None:
    _added(fake)
    e = _refused(app.handle_knowledge_source_update(_update(rate_budget=TWO, include=["pdf"])))
    assert e.to_detail()["code"] == "BAD_CONFIG" and e.extra["reason"] == "rate_alone"
    assert "send it without include" in str(e)
    assert fake.rows[KEY].rate_budget == {}


def test_a_class_the_kind_never_sends_is_refused_naming_its_classes(fake: _Store) -> None:
    with pytest.raises(LoomServerError, match="one of: default"):
        asyncio.run(
            app.handle_knowledge_source_add(_add(rate_budget={"classes": {"users.info": 1}}))
        )
    assert fake.rows == {}
    src = _added(fake)
    fake.rows[KEY] = dataclasses.replace(src, kind="slack")
    e = _refused(
        app.handle_knowledge_source_update(_update(rate_budget={"classes": {"chat.post": 1}}))
    )
    assert "'chat.post' is not a method class of a slack source" in str(e)
    assert "conversations.history" in str(e) and e.extra["reason"] == "rate_budget"


def test_a_burst_with_no_rate_to_shape_is_refused(fake: _Store) -> None:
    """A burst alone binds no draw: refused on add and update, written nowhere; beside a
    per-class rate it is taken."""
    burst = {"burst": 4.0}
    e = _refused(app.handle_knowledge_source_add(_add(rate_budget=burst)))
    assert (e.to_detail()["code"], e.extra["reason"]) == ("BAD_CONFIG", "rate_budget")
    assert str(e).startswith("rate_budget.burst: set declared_rps or classes beside it")
    assert fake.rows == {}
    _added(fake)
    e = _refused(app.handle_knowledge_source_update(_update(rate_budget=burst)))
    assert e.extra["reason"] == "rate_budget" and fake.rows[KEY].rate_budget == {}
    shaped = {"burst": 4.0, "classes": {"default": 1.0}}
    asyncio.run(app.handle_knowledge_source_update(_update(rate_budget=shaped)))
    assert fake.rows[KEY].rate_budget == shaped


@pytest.mark.parametrize(
    "budget",
    [
        {"declared_rps": 0.01, "burst": 10_000.0},
        {"declared_rps": 1.0, "burst": 2.0, "classes": {"default": 0.01}},
    ],
)
def test_a_burst_past_100_seconds_at_its_lowest_rate_is_refused_and_never_read_back(
    fake: _Store, budget: dict[str, Any]
) -> None:
    """Requests sent back to back hold the budget back burst/rate seconds: a burst of
    10,000 at 0.01 a second would hold a raised or cleared rate back for days."""
    e = _refused(app.handle_knowledge_source_add(_add(rate_budget=budget)))
    assert (e.to_detail()["code"], e.extra["reason"]) == ("BAD_CONFIG", "rate_budget")
    assert str(e).startswith("rate_budget.burst: at most 1 at the lowest rate declared")
    assert fake.rows == {} and rate_budget.parsed(budget) is None


def test_a_burst_of_100_seconds_at_its_lowest_rate_is_taken(fake: _Store) -> None:
    """The bound is read to a millionth: 29 at 0.29 a second is 100 seconds, as it reads,
    though 100 * 0.29 is 28.999999999999996 in floating point."""
    budget = {"declared_rps": 0.29, "burst": 29.0}
    assert rate_budget.burst_max(budget) == 29.0 and rate_budget.parsed(budget) == budget
    assert _added(fake, rate_budget=budget).rate_budget == budget
    assert rate_budget.burst_max({"classes": {"default": 2.0, "users.info": 0.5}}) == 50.0
    assert rate_budget.burst_max({}) == 0.0


def test_a_burst_refusal_names_a_cap_a_burst_of_that_value_meets(fake: _Store) -> None:
    """Fails when the refusal prints the cap to fewer digits than it is rounded to: 123.457,
    six significant digits of 123.4567, is itself a burst past the cap."""
    budget = {"declared_rps": 1.234567, "burst": 124.0}
    e = _refused(app.handle_knowledge_source_add(_add(rate_budget=budget)))
    assert str(e).startswith("rate_budget.burst: at most 123.4567 at the lowest rate declared")
    taken = {"declared_rps": 1.234567, "burst": 123.4567}
    assert _added(fake, rate_budget=taken).rate_budget == taken
    assert [rate_budget.millionths(n) for n in (1.0, 100.0, 0.5, 1e6)] == [
        "1",
        "100",
        "0.5",
        "1000000",
    ]


def _admin_refusal(e: LoomServerError) -> None:
    assert (e.status_code, e.to_detail()["code"]) == (403, "AUTH_INSUFFICIENT")
    assert str(e.to_detail()["message"]).startswith(
        "rate_budget is set by a namespace administrator"
    )


def test_a_writer_who_is_no_admin_is_refused(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _added(fake)
    _not_admin(monkeypatch)
    _admin_refusal(_refused(app.handle_knowledge_source_update(_update(rate_budget=TWO))))
    assert fake.rows[KEY].rate_budget == {}


def _owned(monkeypatch: pytest.MonkeyPatch, owned: bool) -> None:
    """Whether the caller owns a connected source, its account standing confirmed."""

    async def access(src: Any, caller: Any) -> tuple[bool, bool]:
        return owned, owned

    monkeypatch.setattr(app, "_source_access", access)


def test_only_the_owner_sets_a_connected_sources_rate(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rate paces the account connection's budget, which the owner's sources in other
    namespaces share: an admin who does not own the source is refused as for its other
    owner-only changes, and the owner needs admin as anyone else does."""
    src = _added(fake)
    fake.rows[KEY] = dataclasses.replace(
        src, credential_mode="connected", owner_subject="bob", connection_id="conn-1"
    )
    _owned(monkeypatch, False)
    e = _refused(app.handle_knowledge_source_update(_update(rate_budget=TWO)))
    assert e.to_detail()["code"] == "CONNECTION_UNAVAILABLE"
    assert fake.rows[KEY].rate_budget == {}
    _owned(monkeypatch, True)
    asyncio.run(app.handle_knowledge_source_update(_update(rate_budget=TWO)))
    assert fake.rows[KEY].rate_budget == TWO
    _not_admin(monkeypatch)
    _admin_refusal(_refused(app.handle_knowledge_source_update(_update(rate_budget={}))))
    assert fake.rows[KEY].rate_budget == TWO


@pytest.mark.parametrize("budget", [{"declared_rps": 0.001}, {"classes": {"default": 0.001}}])
def test_a_rate_below_the_floor_is_refused_and_never_read_back(budget: dict[str, Any]) -> None:
    """A request holds the budget back 1/rate seconds: below 0.01 a typo would hold a
    raised or cleared rate back for hours."""
    with pytest.raises(PydanticValidationError):
        KnowledgeSourceRateBudget(**budget)
    assert rate_budget.parsed(budget) is None
    assert rate_budget.parsed({"declared_rps": rate_budget.RPS_MIN}) == {"declared_rps": 0.01}


def test_a_crawl_source_takes_none(fake: _Store) -> None:
    src = _added(fake)
    fake.rows[KEY] = dataclasses.replace(src, credential_mode="crawl")
    e = _refused(app.handle_knowledge_source_update(_update(rate_budget=TWO)))
    assert e.extra["reason"] == "rate_budget"
    assert "a crawl source's fetches follow its crawl options" in str(e)


def test_a_worker_registration_not_assigned_takes_none(fake: _Store) -> None:
    src = _added(fake)
    fake.rows[KEY] = dataclasses.replace(
        src, credential_mode="worker", access=domain.MIRRORED_ACCESS
    )
    e = _refused(app.handle_knowledge_source_update(_update(rate_budget=TWO)))
    assert e.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert "assigned to a worker; this source is neither" in str(e)


def test_the_audit_rows_name_the_rate_sent(fake: _Store) -> None:
    _added(fake)
    out = asyncio.run(app.handle_knowledge_source_update(_update(rate_budget=TWO)))
    answer = out.model_dump()
    assert app.source_update_audit_subject(_update(rate_budget=TWO), answer)["rate_budget"] == TWO
    assert "rate_budget" not in app.source_update_audit_subject(_update(), answer)
    added = {"name": "design-decks", "kind": "gdrive", "config": {}, "items": [], "include": []}
    subject = app.source_add_audit_subject(_add(rate_budget={}), added)
    assert subject["rate_budget"] == {}


# ---- what the draws run at ----


def test_declared_of_mapping() -> None:
    page = KnowledgeSource(org=ORG, namespace=NS, name="notes", kind="notion", source_id="s1")
    assert source_draw.declared_of(page) == {}
    declared = dataclasses.replace(page, rate_budget={"declared_rps": 2.0, "burst": 4.0})
    assert source_draw.declared_of(declared) == {"default": Declared(2.0, 4.0)}
    chat = dataclasses.replace(
        page, kind="slack", rate_budget={"declared_rps": 0.5, "classes": {"users.info": 1.0}}
    )
    expected = {c: Declared(0.5) for c in slack.METHOD_CLASSES} | {"users.info": Declared(1.0)}
    assert source_draw.declared_of(chat) == expected


# ---- a source assigned to a worker ----


def _assigned_world(registry: _Registry, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The assigned source `notes`, a sync state store that records each write, and a
    role check by the token's roles."""
    registry.rows["notes"] = assigned._row()
    states: dict[str, Any] = {}

    async def read_states(org: str, ns: str, names: dict[str, str], **_: Any) -> dict[str, Any]:
        return {n: states[n] for n in names if n in states}

    async def write_state(org: str, ns: str, name: str, **kw: Any) -> None:
        states[name] = {"state_value": kw["state_value"], "detail": json.dumps(kw["detail"])}
        writes.append(name)

    async def held(org: str, namespace: str, role: Any = None, **_: Any) -> bool:
        from server.auth.context import current_auth

        auth = current_auth()
        return auth is not None and role in auth.roles

    writes: list[str] = []
    monkeypatch.setattr(registry, "read_states", read_states)
    monkeypatch.setattr(registry, "write_state", write_state)
    monkeypatch.setattr(app.authz, "row_in_scope", held)
    return {"states": states, "writes": writes}


def _assigned_update(role: str = "admin", **kw: Any) -> Any:
    async def call() -> Any:
        caller = principal(role, subject=assigned.HOST, namespaces=(assigned.HOME,))
        with acting_as(caller):
            return await app.handle_knowledge_source_update(
                KnowledgeSourceUpdateInput(
                    org=assigned.ORG, namespace=assigned.HOME, name="notes", **kw
                )
            )

    return asyncio.run(call())


def _detail(world: dict[str, Any]) -> dict[str, Any]:
    return json.loads(world["states"]["notes"]["detail"])


def test_assigned_source_rate_budget(registry: _Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _assigned_world(registry, monkeypatch)
    before = registry.rows["notes"]
    out = _assigned_update(rate_budget={"declared_rps": 2.0})
    assert out.copies == "kept"
    detail = _detail(world)
    # In the sync detail, under the sources lease; the registration bytes stay.
    assert detail == {"rate_budget": {"declared_rps": 2.0}}
    assert registry.leases and registry.rows["notes"] is before and registry.written == []
    # A source with no state before reads as never turned.
    assert schedule.turn_state(detail) == schedule.TurnState()
    assert source_draw.declared_of(before, detail) == {"default": Declared(2.0)}
    assert source_draw.declared_of(before) == {}
    # The same value writes nothing; {} stores null, which reads as none, and keeps the
    # rest.
    _assigned_update(rate_budget={"declared_rps": 2.0})
    assert world["writes"] == ["notes"]
    world["states"]["notes"] = {
        "state_value": "stamp",
        "detail": json.dumps({"status": "ok", "rate_budget": {"declared_rps": 2.0}}),
    }
    _assigned_update(rate_budget={})
    assert _detail(world) == {"status": "ok", "rate_budget": None}
    assert source_draw.declared_of(before, _detail(world)) == {}
    assert world["states"]["notes"]["state_value"] == "stamp"
    _assigned_update(rate_budget={})
    assert world["writes"] == ["notes", "notes"]


def test_assigned_source_takes_it_beside_a_pause(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _assigned_world(registry, monkeypatch)
    out = _assigned_update(rate_budget={"declared_rps": 1.0}, paused=True)
    assert out.copies == "none"
    assert decode_assigned_source(registry.rows["notes"])[0].paused is True
    assert _detail(world) == {"rate_budget": {"declared_rps": 1.0}}


def test_assigned_source_refusals(registry: _Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _assigned_world(registry, monkeypatch)
    with pytest.raises(LoomServerError, match="has one method class, default") as e:
        _assigned_update(rate_budget={"classes": {"users.info": 1.0}})
    assert e.value.extra["reason"] == "rate_budget"
    with pytest.raises(LoomServerError, match="a burst alone binds no request") as e:
        _assigned_update(rate_budget={"burst": 2.0})
    assert e.value.extra["reason"] == "rate_budget"
    with pytest.raises(LoomServerError, match="rate_budget.burst: at most 2 at") as e:
        _assigned_update(rate_budget={"declared_rps": 0.02, "burst": 3.0})
    assert e.value.extra["reason"] == "rate_budget"
    with pytest.raises(LoomServerError) as e:
        _assigned_update(rate_budget={"declared_rps": 1.0}, include=["pdf"])
    assert e.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    with pytest.raises(LoomServerError) as e:
        _assigned_update("writer", rate_budget={"declared_rps": 1.0})
    assert (e.value.status_code, e.value.to_detail()["code"]) == (403, "AUTH_INSUFFICIENT")
    assert str(e.value.to_detail()["message"]).startswith(
        "rate_budget is set by a namespace administrator"
    )
    assert world["writes"] == [] and registry.written == []
