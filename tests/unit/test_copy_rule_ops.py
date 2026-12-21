"""`memory.copy_rule.set`, `list` and `delete`: who may store, replace and delete a
copy rule, what a rule may select, what a refusal leaves stored, and what the list
answers of a rule's last run.

The store is an in-memory table that serves the newest version of a rule id, as a
`FINAL` read does. Every "nothing is stored" assertion follows a save that landed, so
a store that drops every write cannot pass it.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.auth import authz
from server.auth.fail_closed import answered_unverified
from server.core import instances, leases, request_work
from server.core.ch import caller_shaped_var
from server.core.ch_params import FIELD_BYTES, format_bind_value
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.app import restricted_access
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_copy_rules import (
    MemoryCopyRuleDeleteInput,
    MemoryCopyRuleListInput,
    MemoryCopyRuleSetInput,
)
from server.memory.app import copy_rules
from server.memory.domain.copy_rules import MAX_RULES, CopyRuleConditions
from server.memory.store import receipt_reads
from server.memory.store.copy_rule_runs import run_row
from server.operations.base import Role
from server.settings import settings
from tests.unit.principals import ORG, acting_as, principal
from tests.unit.single_user import NOT_LOCAL, serve

TEAM, SOURCE = "team", "alice-notes"
# The names of an index's own namespaces: a document mirror and a code store.
MIRROR, CODE_STORE = "acl-" + "0" * 24, "crs-" + "0" * 24
ALICE = principal("writer", subject="alice", service_account=False, namespaces=(TEAM, SOURCE))
BOB = principal("writer", subject="bob", service_account=False, namespaces=(TEAM, SOURCE))
ADMIN = principal("admin", subject="carol", service_account=False, namespaces=(TEAM,))
ROBOT = principal("writer", subject="sa:robot", namespaces=(TEAM, SOURCE))
ROBOT_ADMIN = principal("admin", subject="sa:janitor", namespaces=(TEAM,))


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The handlers over an in-memory store, with the lease held, the fleet at the
    migration and a gate that answers from the principal's own namespaces and roles.
    `runs` holds each rule id's run row, `run_reads` the ids of each read of them,
    `checks` every scope check made, `unverifiable` the namespaces whose check raises
    and `unread` those whose grant could not be read. `standing` is what the check
    of an owner's standing answers and `standing_asked` the arguments of each one
    made."""
    state = SimpleNamespace(
        rows={},
        writes=[],
        held=True,
        schema=copy_rules.COPY_RULES_MIGRATION,
        clock=0,
        runs={},
        run_reads=[],
        checks=[],
        unverifiable=set(),
        unread=set(),
        standing="ok",
        standing_asked=[],
    )

    def at(org: str, namespace: str) -> list[dict[str, Any]]:
        return [
            dict(r) for (o, n, _), r in sorted(state.rows.items()) if (o, n) == (org, namespace)
        ]

    async def find(org: str, namespace: str, rule_id: str) -> dict[str, Any] | None:
        row = state.rows.get((org, namespace, rule_id))
        return dict(row) if row else None

    async def live_count(org: str, namespace: str) -> int:
        return sum(r["tombstoned_at"] is None for r in at(org, namespace))

    async def list_live(org: str, namespace: str, limit: int) -> list[dict[str, Any]]:
        return [r for r in at(org, namespace) if r["tombstoned_at"] is None][:limit]

    async def insert(row: dict[str, Any]) -> None:
        key = (row["org"], row["namespace"], row["rule_id"])
        newest = state.rows.get(key)
        assert newest is None or row["version"] > newest["version"], "a version went back"
        state.rows[key] = dict(row)
        state.writes.append(dict(row))

    async def next_rule_version(*key: str) -> int:
        state.clock += 1
        return state.clock

    @asynccontextmanager
    async def holding(name: str, **kw: Any) -> Any:
        assert name == 'copy-rules:["acme", "team"]' and kw == {"ttl_s": 30, "wait_s": 5.0}
        yield state.held

    async def read_live(ch: Any, *, all_deployments: bool) -> list[dict[str, Any]]:
        assert all_deployments
        return [
            {"schema_version": copy_rules.COPY_RULES_MIGRATION},
            {"schema_version": state.schema},
        ]

    async def for_namespace(org: str, namespace: str, rule_ids: list[str]) -> list[dict[str, Any]]:
        state.run_reads.append(list(rule_ids))
        return [
            dict(run)
            for (o, n, rule_id), run in state.runs.items()
            if (o, n) == (org, namespace) and rule_id in rule_ids
        ]

    async def row_in_scope(
        org: str, namespace: str, role: Role, *, hides_answer: bool = True
    ) -> bool:
        state.checks.append((namespace, role, hides_answer))
        if namespace in state.unverifiable:
            raise OverloadedError("the grants could not be read")
        caller = copy_rules.current_auth()
        return caller is None or (namespace in caller.namespaces and max(caller.roles) >= role)

    async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
        state.checks.append((namespace, role))
        if namespace in state.unverifiable:
            raise OverloadedError("the grants could not be read")
        if namespace in state.unread:
            return None
        caller = copy_rules.current_auth()
        return caller is None or (namespace in caller.namespaces and max(caller.roles) >= role)

    async def standing(org: str, owner: str, source: str, destination: str, at: Any) -> str:
        state.standing_asked.append((org, owner, source, destination, at))
        return str(state.standing)

    for name, fake in (
        ("find", find),
        ("live_count", live_count),
        ("list_live", list_live),
        ("insert", insert),
        ("next_rule_version", next_rule_version),
    ):
        monkeypatch.setattr(copy_rules.repo, name, fake)
    monkeypatch.setattr(copy_rules.run_repo, "for_namespace", for_namespace)
    monkeypatch.setattr(leases, "holding", holding)
    monkeypatch.setattr(instances, "read_live", read_live)
    monkeypatch.setattr(copy_rules, "get_client", lambda: object())
    monkeypatch.setattr(copy_rules, "row_in_scope", row_in_scope)
    # The check a source's name and a last run's reason are told by.
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(copy_rules, "standing", standing)
    return state


def body(rule_id: str = "runbooks", **over: Any) -> MemoryCopyRuleSetInput:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": TEAM,
        "rule_id": rule_id,
        "from_namespace": SOURCE,
        "conditions": {"tags_all": ["runbook"]},
    }
    return MemoryCopyRuleSetInput.model_validate({**fields, **over})


async def save(auth: Any, rule_id: str = "runbooks", **over: Any) -> Any:
    with acting_as(auth):
        return await copy_rules.handle_copy_rule_set(body(rule_id, **over))


async def delete(auth: Any, rule_id: str = "runbooks") -> Any:
    with acting_as(auth):
        return await copy_rules.handle_copy_rule_delete(
            MemoryCopyRuleDeleteInput(org=ORG, namespace=TEAM, rule_id=rule_id)
        )


async def listed(rule_id: str | None = None, auth: Any = None) -> list[Any]:
    with acting_as(auth):
        out = await copy_rules.handle_copy_rule_list(
            MemoryCopyRuleListInput(org=ORG, namespace=TEAM, rule_id=rule_id)
        )
    return out.rules


def ran(rules: Any, rule_id: str = "runbooks", **over: Any) -> dict[str, Any]:
    """A run row stored for `rule_id`, started a minute after the rule was saved."""
    rule = rules.rows[(ORG, TEAM, rule_id)]
    started = rule["created_at"] + timedelta(minutes=1)
    columns: dict[str, Any] = {
        "org": ORG,
        "namespace": TEAM,
        "rule_id": rule_id,
        "from_namespace": rule["from_namespace"],
        "revision": rule["revision"],
        "trigger": "schedule",
        "started_at": started,
        "finished_at": started + timedelta(seconds=2),
        "outcome": "refused",
        "reason": "restricted",
        "applied": 0,
        "failed": 0,
        "pending": 3,
        "version": 1,
    }
    row = run_row(**{**columns, **over})
    rules.runs[(ORG, TEAM, rule_id)] = row
    return row


async def refused(
    rules: Any, error: type[LoomServerError], auth: Any, rule_id: str = "other", **over: Any
) -> LoomServerError:
    """The refusal of a save made after one that landed, which stays the only write."""
    await save(ALICE, "sentinel")
    written = len(rules.writes)
    assert written >= 1
    with pytest.raises(error) as caught:
        await save(auth, rule_id, **over)
    assert len(rules.writes) == written
    return caught.value


async def test_a_person_saves_a_paused_rule_owned_by_the_token_subject(rules: Any) -> None:
    out = await save(ALICE)
    assert out.revised and out.rule.model_dump(exclude={"created_at", "updated_at"}) == {
        "rule_id": "runbooks",
        "from_namespace": SOURCE,
        "conditions": {"tags_all": ["runbook"]},
        "enabled": False,
        "revision": 1,
        "owner": "alice",
        "readable": True,
        "schedule": None,
        "executed_as": "copy_rule:runbooks@1",
        "last_run": None,
        "next_due": None,
    }
    assert rules.rows[(ORG, TEAM, "runbooks")]["schedule_hours"] == 0
    assert [r.rule_id for r in await listed()] == ["runbooks"]
    assert await listed("absent") == []


async def test_a_service_account_cannot_set_a_rule(rules: Any) -> None:
    error = await refused(rules, AuthInsufficientError, ROBOT)
    assert str(error) == "a person saves a copy rule"


async def test_no_rule_is_stored_with_sign_in_off(rules: Any) -> None:
    for nobody in (None, principal("writer", subject="", service_account=False)):
        error = await refused(rules, AuthInsufficientError, nobody)
        assert str(error) == "a person saves a copy rule"


async def test_only_the_owner_replaces_a_rule(rules: Any) -> None:
    await save(ALICE)
    for change in ({"enabled": True}, {"conditions": {"pinned": True}}, {}):
        await refused(rules, AuthInsufficientError, BOB, "runbooks", **change)
    [rule] = await listed("runbooks")
    assert (rule.owner, rule.revision, rule.enabled) == ("alice", 1, False)
    assert rule.conditions == {"tags_all": ["runbook"]}


async def test_a_changed_condition_raises_the_revision_and_a_pause_does_not(rules: Any) -> None:
    first = await save(ALICE)
    enabled = await save(ALICE, enabled=True)
    assert (enabled.rule.revision, enabled.rule.enabled, enabled.revised) == (1, True, False)
    assert enabled.rule.created_at == first.rule.created_at
    written = len(rules.writes)
    same = await save(ALICE, enabled=True, conditions={"tags_all": ["runbook", "runbook"]})
    assert (same.rule.revision, same.revised, len(rules.writes)) == (1, False, written)
    changed = await save(ALICE, enabled=True, conditions={"tags_all": ["runbook"], "pinned": True})
    assert (changed.rule.revision, changed.revised) == (2, True)
    assert changed.rule.conditions == {"pinned": True, "tags_all": ["runbook"]}
    # A full replace: `enabled` left out stores false, and that alone is no revision.
    paused = await save(ALICE, conditions={"tags_all": ["runbook"], "pinned": True})
    assert (paused.rule.revision, paused.rule.enabled, paused.revised) == (2, False, False)


async def test_a_set_over_a_deleted_id_starts_above_its_revision(rules: Any) -> None:
    await save(ALICE)
    await save(ALICE, conditions={"key_prefix": "runbook/"})
    assert (await delete(ALICE)).deleted
    assert await listed() == []
    again = await save(BOB, conditions={"tags_all": ["runbook"]})
    assert (again.rule.revision, again.rule.owner, again.revised) == (3, "bob", True)


async def test_a_rule_keeps_its_source(rules: Any) -> None:
    await save(ALICE)
    other = principal("writer", subject="alice", service_account=False, namespaces=(TEAM, "x"))
    error = await refused(rules, PreconditionFailedError, other, "runbooks", from_namespace="x")
    assert "a rule keeps its source" in str(error)
    assert (await listed("runbooks"))[0].from_namespace == SOURCE


@pytest.mark.parametrize(
    "ends",
    [
        {"from_namespace": TEAM},
        {"from_namespace": "col-shared"},
        {"from_namespace": "col-me-alice"},
        {"from_namespace": "@me"},
        {"from_namespace": MIRROR},
        {"from_namespace": CODE_STORE},
        {"namespace": "col-shared"},
        {"namespace": MIRROR},
        {"namespace": CODE_STORE},
    ],
    ids=[
        "from itself",
        "from a collection",
        "from a personal collection",
        "from @me",
        "from a mirror",
        "from a code store",
        "into a collection",
        "into a mirror",
        "into a code store",
    ],
)
async def test_a_rule_cannot_read_its_own_namespace_a_collection_or_an_index(
    rules: Any, ends: dict[str, str]
) -> None:
    await refused(rules, ValidationError, ALICE, **ends)


async def test_a_source_the_caller_cannot_read_is_refused(rules: Any) -> None:
    unreadable = await refused(rules, AuthInsufficientError, ALICE, from_namespace="bobs-notes")
    missing = await refused(rules, AuthInsufficientError, ALICE, from_namespace="no-such-place")
    assert str(unreadable) == "'alice' cannot read 'acme/bobs-notes'; cannot copy from it"
    assert str(missing) == str(unreadable).replace("bobs-notes", "no-such-place")
    assert (unreadable.code, unreadable.status_code) == (missing.code, missing.status_code)


@pytest.mark.parametrize(
    "conditions",
    [{"colour": "x"}, {"tags_all": ["a"], "colour": "x"}, {"pinned": False}, {"key_prefix": ""}],
    ids=["unknown alone", "unknown beside a known one", "pinned false", "empty prefix"],
)
def test_an_unknown_condition_is_refused(conditions: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        body(conditions=conditions)


@pytest.mark.parametrize(
    "conditions",
    [
        {},
        {"agent": "a"},
        {"updated_within_days": 7},
        {"agent": "a", "updated_within_days": 7},
        {"tags_all": [], "tags_any": []},
        {"memory_type": "profile"},
        {"memory_type": "definition", "pinned": True},
    ],
    ids=["none", "agent", "age", "agent and age", "empty tags", "profile", "definition"],
)
def test_conditions_need_a_selecting_predicate(conditions: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        body(conditions=conditions)


@pytest.mark.parametrize("auth", [ADMIN, ROBOT_ADMIN], ids=["a person", "a service account"])
async def test_an_administrator_deletes_another_persons_rule(rules: Any, auth: Any) -> None:
    await save(ALICE)
    out = await delete(auth)
    assert (out.rule_id, out.deleted) == ("runbooks", True)
    assert await listed() == []
    tombstone = rules.rows[(ORG, TEAM, "runbooks")]
    assert tombstone["tombstoned_at"] is not None and tombstone["owner"] == "alice"
    assert not (await delete(auth)).deleted
    with pytest.raises(NotFoundError):
        await delete(auth, "never-saved")


async def test_a_writer_cannot_delete_another_persons_rule(rules: Any) -> None:
    await save(ALICE)
    written = len(rules.writes)
    for other in (BOB, ROBOT):
        with pytest.raises(AuthInsufficientError):
            await delete(other)
    assert len(rules.writes) == written and [r.rule_id for r in await listed()] == ["runbooks"]
    assert (await delete(ALICE)).deleted


async def test_a_namespace_holds_at_most_100_rules(rules: Any) -> None:
    for n in range(MAX_RULES):
        await save(ALICE, f"rule-{n:03d}")
    with pytest.raises(PreconditionFailedError) as caught:
        await save(ALICE, "one-more")
    assert f"at most {MAX_RULES}" in str(caught.value)
    assert len(rules.writes) == MAX_RULES and await listed("one-more") == []
    # A stored rule is still replaced at the ceiling, and a delete frees a place.
    assert (await save(ALICE, "rule-000", enabled=True)).rule.enabled
    assert (await delete(ALICE, "rule-001")).deleted
    assert (await save(ALICE, "one-more")).rule.revision == 1
    assert len(await listed()) == MAX_RULES


async def test_set_waits_for_the_fleet(rules: Any) -> None:
    rules.schema = copy_rules.COPY_RULES_MIGRATION - 1
    with pytest.raises(OverloadedError) as caught:
        await save(ALICE)
    assert caught.value.extra["retry_after_s"] == 30 and rules.writes == []
    rules.schema = copy_rules.COPY_RULES_MIGRATION
    assert (await save(ALICE)).rule.revision == 1


async def test_a_rule_this_build_cannot_parse_lists_as_unreadable(rules: Any) -> None:
    await save(ALICE)
    await save(ALICE, "later")
    await save(ALICE, "broken")
    rules.rows[(ORG, TEAM, "later")]["conditions"] = '{"tags_all":["a"],"min_age_hours":4}'
    rules.rows[(ORG, TEAM, "broken")]["conditions"] = "not json"
    by_id = {r.rule_id: r for r in await listed()}
    assert sorted(by_id) == ["broken", "later", "runbooks"]
    assert by_id["runbooks"].readable
    assert not by_id["later"].readable
    assert by_id["later"].conditions == {"tags_all": ["a"], "min_age_hours": 4}
    assert (by_id["broken"].readable, by_id["broken"].conditions) == (False, {})
    assert not (await listed("later"))[0].readable


async def test_set_and_delete_answer_503_when_the_lease_is_not_held(rules: Any) -> None:
    await save(ALICE)
    written = len(rules.writes)
    rules.held = False
    with pytest.raises(OverloadedError):
        await save(ALICE, enabled=True)
    with pytest.raises(OverloadedError):
        await delete(ALICE)
    assert len(rules.writes) == written
    [rule] = await listed()
    assert not rule.enabled


def test_the_copy_rules_gate_names_its_migration_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.memory_copy_rules\b")
    files = [f.name for f in sorted(migrations.glob("*.sql")) if creates.search(f.read_text())]
    assert files == [f"{copy_rules.COPY_RULES_MIGRATION:03d}_memory_copy_rules.sql"]


async def test_the_local_single_user_owns_its_rules(
    rules: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call without a token on a single-user server only this machine
    reaches cannot save a rule, or the rule is owned by someone else than `you`; or
    when any other server stores one for a call without a token."""
    serve(monkeypatch)
    out = await save(None)
    assert out.revised and out.rule.owner == "you"
    for posture in NOT_LOCAL.values():
        serve(monkeypatch, **posture)
        error = await refused(rules, AuthInsufficientError, None)
        assert str(error) == "a person saves a copy rule"


def test_the_copy_rule_runs_gate_names_its_migration_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.memory_copy_rule_runs\b")
    files = [f.name for f in sorted(migrations.glob("*.sql")) if creates.search(f.read_text())]
    assert files == [f"{copy_rules.COPY_RULE_RUNS_MIGRATION:03d}_memory_copy_rule_runs.sql"]


async def test_set_answers_no_last_run_and_no_next_due(rules: Any) -> None:
    await save(ALICE, enabled=True)
    ran(rules)
    consented = await save(ALICE, enabled=True, schedule_hours=24, schedule_revision=1)
    assert consented.rule.schedule.live
    # The rule ran and is scheduled: the list answers both, the save neither.
    assert (consented.rule.last_run, consented.rule.next_due) == (None, None)
    [rule] = await listed(auth=ALICE)
    assert rule.last_run is not None and rule.next_due is not None
    assert rule.model_dump(exclude={"last_run", "next_due"}) == consented.rule.model_dump(
        exclude={"last_run", "next_due"}
    )


async def test_the_list_answers_the_last_run_and_when_the_rule_is_due(rules: Any) -> None:
    await save(ALICE, enabled=True)
    await save(ALICE, "idle", enabled=True)
    schedule = (await save(ALICE, enabled=True, schedule_hours=6, schedule_revision=1)).rule
    never = (await save(ALICE, "idle", enabled=True, schedule_hours=6, schedule_revision=1)).rule
    row = ran(rules, outcome="ran", reason="", applied=4, failed=1)
    by_id = {r.rule_id: r for r in await listed(auth=ALICE)}
    assert by_id["runbooks"].last_run.model_dump() == {
        "revision": 1,
        "trigger": "schedule",
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "outcome": "ran",
        "reason": "",
        "applied": 4,
        "failed": 1,
        "pending": 3,
    }
    assert by_id["runbooks"].next_due == row["started_at"] + timedelta(hours=6)
    assert by_id["runbooks"].schedule == schedule.schedule
    # A scheduled rule that never ran is due at its consent.
    assert (by_id["idle"].last_run, by_id["idle"].next_due) == (
        None,
        never.schedule.consented_at,
    )
    # A failed run is due an hour after its start, and a pause leaves no due time.
    failed = ran(rules, outcome="failed", reason="error")
    [retried] = await listed("runbooks", ALICE)
    assert retried.next_due == failed["started_at"] + timedelta(hours=1)
    await save(ALICE)
    [paused] = await listed("runbooks", ALICE)
    assert (paused.next_due, paused.last_run.outcome) == (None, "failed")
    assert not paused.schedule.live


async def test_a_run_of_a_deleted_rule_is_not_the_last_run_of_the_rule_saved_again(
    rules: Any,
) -> None:
    await save(ALICE)
    ran(rules)
    assert (await listed(auth=ALICE))[0].last_run is not None
    written = len(rules.writes)
    assert (await delete(ALICE)).deleted
    # The delete wrote the rule's tombstone and left the run row as it was.
    assert len(rules.writes) == written + 1 and list(rules.runs) == [(ORG, TEAM, "runbooks")]
    # The run started before the id was saved again.
    rules.runs[(ORG, TEAM, "runbooks")]["started_at"] -= timedelta(hours=1)
    await save(ALICE)
    created = rules.rows[(ORG, TEAM, "runbooks")]["created_at"]
    assert rules.runs[(ORG, TEAM, "runbooks")]["started_at"] < created
    [rule] = await listed(auth=ALICE)
    assert rule.last_run is None
    assert rules.run_reads[-1] == ["runbooks"]


async def test_the_reason_is_read_by_the_owner_and_by_a_reader_of_the_source(rules: Any) -> None:
    await save(ALICE)
    ran(rules)
    viewer = principal("viewer", subject="dan", service_account=False, namespaces=(TEAM,))

    async def reason(auth: Any) -> tuple[str | None, str, int]:
        [rule] = await listed(auth=auth)
        return rule.last_run.reason, rule.last_run.outcome, rule.last_run.pending

    rules.checks.clear()
    assert await reason(ALICE) == ("restricted", "refused", 3)
    # One check for each list, the owner's included: it also decides the source's name.
    assert rules.checks == [(SOURCE, Role.VIEWER)]
    assert await reason(BOB) == ("restricted", "refused", 3)
    # A viewer of the destination alone reads the outcome and the counts.
    assert await reason(viewer) == (None, "refused", 3)
    assert rules.checks == [(SOURCE, Role.VIEWER)] * 3
    # With sign-in off there is no caller to withhold from.
    assert await reason(None) == ("restricted", "refused", 3)
    # A check that cannot be made withholds, and the list still answers.
    rules.unverifiable.add(SOURCE)
    assert await reason(BOB) == (None, "refused", 3)
    assert await reason(ALICE) == ("restricted", "refused", 3)


@pytest.mark.parametrize(("failed", "logged"), [("unverifiable", True), ("unread", False)])
async def test_a_source_whose_reach_could_not_be_checked_is_withheld_and_marks_the_request(
    rules: Any, caplog: pytest.LogCaptureFixture, failed: str, logged: bool
) -> None:
    """Fails when a check that could not be made fails the list, names the source or
    serves the reason, or leaves the request unmarked."""
    await save(ALICE)
    ran(rules)
    request_work.begin()
    with caplog.at_level("WARNING", logger=restricted_access.__name__):
        [readable] = await listed(auth=BOB)
        assert (readable.from_namespace, readable.last_run.reason) == (SOURCE, "restricted")
        assert not answered_unverified() and caplog.records == []
        getattr(rules, failed).add(SOURCE)
        [withheld] = await listed(auth=BOB)
    assert (withheld.from_namespace, withheld.last_run.reason) == ("", None)
    assert withheld.last_run.outcome == "refused" and answered_unverified()
    raised = (
        "memory.copy_rule.list: the caller's reach of a namespace the answer names could not "
        "be checked (OverloadedError); the name is withheld"
    )
    assert [record.getMessage() for record in caplog.records] == ([raised] if logged else [])


async def test_a_namespace_with_no_rule_reads_no_run_and_a_failed_read_fails_the_list(
    rules: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await listed(auth=ALICE) == [] and await listed("absent", ALICE) == []
    assert rules.run_reads == [] and rules.checks == []
    await save(ALICE)

    async def unreadable(*args: Any) -> list[dict[str, Any]]:
        raise OverloadedError("the run rows could not be read")

    monkeypatch.setattr(copy_rules.run_repo, "for_namespace", unreadable)
    with pytest.raises(OverloadedError, match="could not be read"):
        await listed(auth=ALICE)


async def test_a_list_of_100_rules_from_20_sources_makes_20_scope_checks_and_one_run_read(
    rules: Any,
) -> None:
    sources = [f"notes-{n:02d}" for n in range(20)]
    owner = principal("writer", subject="alice", service_account=False, namespaces=(TEAM, *sources))
    # A reader of the destination and of every second source.
    reader = principal(
        "viewer", subject="dan", service_account=False, namespaces=(TEAM, *sources[::2])
    )
    for n in range(MAX_RULES):
        rule_id = f"rule-{n:03d}"
        await save(owner, rule_id, from_namespace=sources[n % 20])
        ran(rules, rule_id)
    # A deleted rule's run row is stored beside them and is never asked for.
    rules.runs[(ORG, TEAM, "deleted")] = {**rules.runs[(ORG, TEAM, "rule-000")]}
    rules.checks.clear()
    answered = await listed(auth=reader)
    assert [r.rule_id for r in answered] == [f"rule-{n:03d}" for n in range(MAX_RULES)]
    assert rules.run_reads == [[r.rule_id for r in answered]]
    assert rules.checks == [(source, Role.VIEWER) for source in sources]
    for rule in answered:
        readable = rule.from_namespace in reader.namespaces
        assert rule.last_run.reason == ("restricted" if readable else None), rule.rule_id
        assert rule.last_run.outcome == "refused"
    # The owner's list takes the same checks, and one named rule one read of one id.
    rules.checks.clear()
    assert all(r.last_run.reason == "restricted" for r in await listed(auth=owner))
    assert rules.checks == [(source, Role.VIEWER) for source in sources]
    assert len(rules.run_reads) == 2
    rules.checks.clear()
    [one] = await listed("rule-007", reader)
    assert rules.run_reads[2] == ["rule-007"]
    assert rules.checks == [("notes-07", Role.VIEWER)]
    assert one.last_run.reason is None


async def test_a_source_is_named_only_to_a_reader_of_it(
    rules: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The administrator of the destination reads neither source. Fails when it is told
    either name, whether or not the source is restricted, or when the owner, who reads
    both, is told them without the note a read of each leaves."""
    noted: list[tuple[str, str, str]] = []

    async def note(auth: Any, *, op: str, org: str, namespace: str, transport: str) -> bool:
        noted.append((op, namespace, transport))
        return True

    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    owner = principal(
        "writer", subject="alice", service_account=False, namespaces=(TEAM, SOURCE, "team-notes")
    )
    await save(owner)
    await save(owner, "shared", from_namespace="team-notes")
    request_work.begin().admitted = (ORG, TEAM)
    assert [(r.rule_id, r.from_namespace) for r in await listed(auth=ADMIN)] == [
        ("runbooks", ""),
        ("shared", ""),
    ]
    assert noted == []
    assert [r.from_namespace for r in await listed(auth=owner)] == [SOURCE, "team-notes"]
    # `note_restricted_access` writes a row for a restricted namespace alone.
    assert noted == [
        ("memory.copy_rule.list", SOURCE, "copy_rule"),
        ("memory.copy_rule.list", "team-notes", "copy_rule"),
    ]


# The owner's standing: a consent is stored only while its owner reaches both namespaces
# with no token.

CONSENT = {"enabled": True, "schedule_hours": 24, "schedule_revision": 1}


@pytest.mark.parametrize(
    ("answer", "sign_in", "error", "status", "message"),
    [
        (
            "restricted",
            True,
            ValidationError,
            422,
            "a scheduled run never reads a restricted namespace",
        ),
        (
            "owner_lost_access",
            True,
            AuthInsufficientError,
            403,
            "a scheduled run reads with the grants of its owner: 'alice' needs a viewer grant "
            "on 'acme/alice-notes' and a writer grant on 'acme/team'; access from the claims of "
            "a token or a role is not enough",
        ),
        (
            "owner_revoked",
            True,
            AuthInsufficientError,
            403,
            "the owner's sign-in is revoked or deactivated: a schedule cannot be consented to",
        ),
        (
            "unverified",
            True,
            BackendUnavailableError,
            503,
            "the owner's access could not be checked: nothing was stored",
        ),
        (
            "unverified",
            False,
            PreconditionFailedError,
            409,
            "a schedule needs a deployment that requires sign-in: nothing vouches for its "
            "owner here",
        ),
    ],
)
async def test_each_standing_refusal_stores_nothing_and_names_its_reason(
    rules: Any,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    sign_in: bool,
    error: type[LoomServerError],
    status: int,
    message: str,
) -> None:
    await save(ALICE, enabled=True)
    stored = dict(rules.rows[(ORG, TEAM, "runbooks")])
    rules.standing = answer
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: sign_in)
    # The refused body also pauses the rule: nothing of it is stored.
    refusal = await refused(rules, error, ALICE, "runbooks", **{**CONSENT, "enabled": False})
    assert (refusal.status_code, str(refusal)) == (status, message)
    detail = refusal.to_detail()
    assert detail["reason"] == answer and detail["code"] == error.code
    # Only a check that could not be made is worth a retry.
    assert (detail.get("retry_after_s") == 1) == (status == 503)
    assert (refusal.headers() is None) == (status != 503)
    assert rules.rows[(ORG, TEAM, "runbooks")] == stored
    if not sign_in:
        # No retry changes it, so it is refused before the owner's standing is asked,
        # and a save that stores no consent still lands.
        assert rules.standing_asked == []
        assert not (await save(ALICE, enabled=False)).rule.enabled
        return
    [(org, owner, source, destination, at)] = rules.standing_asked
    assert (org, owner, source, destination) == (ORG, "alice", SOURCE, TEAM)
    # The consent the same save stores once the owner has standing carries its own time.
    rules.standing = "ok"
    consented = await save(ALICE, **CONSENT)
    assert consented.rule.schedule.live
    assert rules.standing_asked[1][4] == consented.rule.schedule.consented_at >= at


async def test_a_save_that_stores_no_new_consent_makes_no_check(rules: Any) -> None:
    await save(ALICE, enabled=True)
    assert rules.standing_asked == []
    await save(ALICE, **CONSENT)
    assert len(rules.standing_asked) == 1
    rules.standing = "owner_lost_access"
    writes = len(rules.writes)
    # The same consent again, a pause, a resume, and the schedule turned off.
    again = await save(ALICE, **CONSENT)
    paused = await save(ALICE, enabled=False)
    resumed = await save(ALICE, enabled=True)
    assert again.rule.schedule == paused.rule.schedule.model_copy(update={"live": True})
    assert resumed.rule.schedule == again.rule.schedule
    off = await save(ALICE, enabled=True, schedule_hours=0)
    assert off.rule.schedule is None and len(rules.writes) == writes + 3
    # A revision the save itself stores carries no consent, so none is checked either.
    await refused(
        rules, PreconditionFailedError, ALICE, "runbooks", conditions={"pinned": True}, **CONSENT
    )
    assert len(rules.standing_asked) == 1
    # A consent after the schedule was turned off is a new one, whatever `enabled` says.
    await refused(rules, AuthInsufficientError, ALICE, "runbooks", **CONSENT)
    await refused(rules, AuthInsufficientError, ALICE, "runbooks", **{**CONSENT, "enabled": False})
    assert len(rules.standing_asked) == 3


_SERVED = {"tags_all": ["runbook"], "served_to": {"readers": 3, "within_days": 30}}


async def test_a_save_with_served_to_is_refused_while_receipts_are_off(
    rules: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With receipts off the condition would read as one nothing matches: the save is a
    422 that stores nothing, and the same body is stored once receipts are on. A rule
    without the condition is saved either way."""
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    error = await refused(rules, ValidationError, ALICE, conditions=_SERVED)
    assert (error.status_code, error.extra) == (422, {"reason": "usage_unavailable"})
    assert (
        str(error)
        == copy_rules.USAGE_UNAVAILABLE
        == "a served_to condition needs read receipts, which are turned off on this deployment"
    )
    assert (await save(ALICE, "plain")).revised
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    out = await save(ALICE, "other", conditions=_SERVED)
    assert out.rule.conditions == _SERVED and out.rule.readable


async def test_a_stored_served_to_rule_is_paused_and_unscheduled_while_receipts_are_off(
    rules: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save that stores no conditions is not refused: with receipts off the owner
    pauses a stored rule that holds the condition, resumes it and ends its schedule, so
    its recorded runs can be stopped without deleting it. A save that stores conditions
    holding it, over the same id or a deleted one, is refused."""
    await save(ALICE, conditions=_SERVED, enabled=True)
    assert (await save(ALICE, conditions=_SERVED, **CONSENT)).rule.schedule.live
    monkeypatch.setattr(settings, "read_receipts_enabled", False)

    paused = await save(ALICE, conditions=_SERVED, enabled=False)
    assert (paused.revised, paused.rule.enabled, paused.rule.revision) == (False, False, 1)
    resumed = await save(ALICE, conditions=_SERVED, enabled=True)
    assert resumed.rule.enabled and resumed.rule.schedule.live
    ended = await save(ALICE, conditions=_SERVED, enabled=True, schedule_hours=0)
    assert ended.rule.schedule is None and ended.rule.conditions == _SERVED

    fewer = {**_SERVED, "served_to": {"readers": 2, "within_days": 30}}
    for conditions in (fewer, {**_SERVED, "pinned": True}):
        error = await refused(rules, ValidationError, ALICE, "runbooks", conditions=conditions)
        assert error.extra == {"reason": "usage_unavailable"}
    assert rules.rows[(ORG, TEAM, "runbooks")]["revision"] == 1
    await delete(ALICE)
    again = await refused(rules, ValidationError, ALICE, "runbooks", conditions=_SERVED)
    assert again.extra == {"reason": "usage_unavailable"}
    # The condition taken out of the stored rule is a save like any other.
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    await save(ALICE, conditions=_SERVED)
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    plain = await save(ALICE, conditions={"tags_all": ["runbook"]})
    assert (plain.revised, plain.rule.conditions) == (True, {"tags_all": ["runbook"]})


class _Statements:
    """A client that answers no row and keeps each statement with whether it ran under
    the caller-shaped ceilings."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, bool]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.seen.append((sql, caller_shaped_var.get()))
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> None:
        self.seen.append((sql, caller_shaped_var.get()))


async def _evaluated(conditions: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> _Statements:
    """The statements one preview of a rule with `conditions` sends, over a source that
    holds nothing."""

    @asynccontextmanager
    async def published_reads(org: str, namespaces: list[str]) -> Any:
        yield

    monkeypatch.setattr(copy_rules.pg_validation, "published_reads", published_reads)
    ch = _Statements()
    await copy_rules._evaluate(
        ORG,
        TEAM,
        "runbooks",
        SOURCE,
        CopyRuleConditions.model_validate(conditions),
        dry_run=True,
        scope=WHOLE_NAMESPACE,
        now=naive_utc_now(),
        ch=ch,
    )
    return ch


async def test_an_evaluation_without_served_to_makes_no_receipts_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule without the condition reads what it read before the condition existed: no
    statement names the receipts and none runs under the caller-shaped ceilings, with
    receipts on or off. The same evaluation of a rule that holds it reads the receipts
    under the ceilings, so the record is not blind."""
    for enabled in (True, False):
        monkeypatch.setattr(settings, "read_receipts_enabled", enabled)
        plain = await _evaluated({"tags_all": ["runbook"]}, monkeypatch)
        assert len(plain.seen) == 2
        assert not any("read_receipts" in sql or shaped for sql, shaped in plain.seen)

    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    served = await _evaluated(_SERVED, monkeypatch)
    [candidates, copies] = served.seen
    assert "FROM loom.read_receipts" in candidates[0] and candidates[1] is True
    assert "uniqUpTo(20)" in candidates[0] and "{served_readers:UInt8}" in candidates[0]
    assert "read_receipts" not in copies[0] and copies[1] is False

    # Receipts off: the refusal comes before any statement.
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    with pytest.raises(ValidationError) as refusal:
        await _evaluated(_SERVED, monkeypatch)
    assert refusal.value.extra == {"reason": "usage_unavailable"}


async def test_a_served_to_rule_with_a_key_prefix_reads_the_receipts_under_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The receipts a rule's candidates are selected by are those under its
    `key_prefix`, a range of the receipts' sort key, so a longer prefix reads fewer. A
    rule that states none reads the namespace's."""
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    [(under, _), _] = (await _evaluated({**_SERVED, "key_prefix": "runbook/"}, monkeypatch)).seen
    receipts = under.split("FROM loom.read_receipts")[1]
    assert "kind = 'memory' AND startsWith(item_key, {c_prefix:String})" in receipts
    [(whole, _), _] = (await _evaluated(_SERVED, monkeypatch)).seen
    assert "FROM loom.read_receipts" in whole and "c_prefix" not in whole


async def test_the_readers_read_answers_every_pair_a_form_field_at_a_time() -> None:
    """A bound list travels as one form field, which ClickHouse refuses past
    `http_max_field_value_size` ("Field value too long"). The pairs of 1,000 candidates
    with 100-byte keys are 174 KB as one list: they go out in fields of at most
    `FIELD_BYTES`, each statement's keys those of its own pairs, and every pair is
    answered."""
    pairs = [(f"runbook/{i:04d}/" + "k" * 87, f"{i:064x}") for i in range(1000)]
    sent: list[dict[str, Any]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(params)
            return [
                {"item_key": key, "content_sha256": sha, "readers": [f"reader-{sha[-4:]}"]}
                for key, sha in params["pairs"]
            ]

    read = await receipt_reads.readers_by_key(
        ORG,
        SOURCE,
        pairs,
        since=naive_utc_now(),
        ch=_CH(),  # type: ignore[arg-type]
    )
    assert len(sent) > 1
    for params in sent:
        assert len(format_bind_value(params["pairs"]).encode()) <= FIELD_BYTES
        assert len(format_bind_value(params["keys"]).encode()) <= FIELD_BYTES
        assert params["keys"] == sorted({key for key, _ in params["pairs"]})
    assert [pair for params in sent for pair in params["pairs"]] == pairs
    assert read == {pair: frozenset({f"reader-{pair[1][-4:]}"}) for pair in pairs}
