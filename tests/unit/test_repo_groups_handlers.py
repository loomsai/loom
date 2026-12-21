"""`code.repo_group.list`, `set` and `delete`, the authorization every read op given
`repo_group` runs (`groups.authorize`), and an edit's audit row as `audit.list` answers it:
who sees a group, who edits it, what a refusal names, and what an edit leaves stored.

The store is an in-memory table that serves the newest version of a group, as a `FINAL`
read does. The directory gate is a table per caller: a namespace the caller holds is
readable, one in `request_only` is listed for the caller to request, any other is hidden.
A check that cannot decide answers as production does: the gate lists its member as
`unchecked_gate` says (request-only or hidden), and the grant check `row_in_scope` takes
refuses and marks the request unverified. Every "nothing is stored" assertion follows a
write that landed, so a store that drops every write cannot pass it.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Collection
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import authz, fail_closed
from server.code.api.models_repo_groups import (
    CodeRepoGroupDeleteInput,
    CodeRepoGroupListInput,
    CodeRepoGroupSetInput,
)
from server.code.api.models_status import CodeIndexStatusInput, CodeIndexStatusOutput
from server.code.app import groups, index_status, repo_groups, repos
from server.code.domain.repo_groups import MAX_GROUPS_PER_ORG, GroupRecord
from server.code.domain.scope import reset_code_scope, set_code_scope
from server.code.store import repo_groups as store
from server.core import leases, request_work, ttl_cache
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.insights.api.models_audit import AuditListInput
from server.insights.app import audit
from server.insights.store.audit import AuditRow
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from server.transport import http as http_mod
from server.transport import mcp_call, mcp_op, mcp_outcome
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.principals import ORG, acting_as, principal

INDEXED = ("orders", "billing", "ledger", "pending", "secret")
ALICE = principal("admin", subject="alice", namespaces=("orders", "billing", "ledger"))
BOB = principal("viewer", subject="bob", namespaces=("orders", "billing"))
CAROL = principal("admin", subject="carol", namespaces=("orders",))
EVE = principal("admin", subject="eve", org="globex", namespaces=INDEXED)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        rows={},
        writes=[],
        tokens=[],
        indexed=set(INDEXED),
        request_only={"pending"},
        unverifiable=set(),
        unchecked_gate=False,
        gate_calls=0,
        held=True,
        locks={},
        claims=[],
        cached_fills=0,
        fresh_reads=[],
    )

    async def fetch_group(org: str, name: str) -> GroupRecord | None:
        return state.rows.get((org, name))

    async def groups_of_org(org: str, *, fresh: bool = False, ch: Any = None) -> list[GroupRecord]:
        if fresh:
            state.fresh_reads.append(org)
        else:
            state.cached_fills += 1
        return sorted(
            (r for (o, _), r in state.rows.items() if o == org and not r.is_deleted),
            key=lambda r: r.repo_group,
        )

    async def write_group(rec: GroupRecord, *, base_version: int, ch: Any = None) -> None:
        stored = state.rows.get((rec.org, rec.repo_group))
        assert stored is None or rec.version > stored.version, "a version went back"
        assert base_version == (stored.version if stored else 0)
        state.rows[(rec.org, rec.repo_group)] = rec
        state.writes.append(rec)
        state.tokens.append(f"code.repo_group:{rec.org}:{rec.repo_group}:{base_version}")

    def gate(auth: Any, ns: str) -> bool | None:
        if ns in state.unverifiable:
            return state.unchecked_gate
        if auth is None or ns in auth.namespaces:
            return True
        return False if ns in state.request_only else None

    async def listing_gates(
        auth: Any, org: str, namespaces: Collection[str] | None = None
    ) -> dict[str, bool | None]:
        state.gate_calls += 1
        if auth is not None and auth.org not in (org, "*"):
            return {}
        asked = state.indexed if namespaces is None else namespaces
        return {ns: gate(auth, ns) for ns in asked if ns in state.indexed}

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        if namespace in state.unverifiable:
            return None
        caller = repo_groups.current_auth()
        return caller is None or (
            caller.org == org and namespace in caller.namespaces and max(caller.roles) >= role
        )

    async def scope_refusal(
        message: str, required_role: Role, org: str, *namespaces: str
    ) -> AuthInsufficientError:
        return AuthInsufficientError(message)

    @asynccontextmanager
    async def holding(name: str, **kw: Any) -> Any:
        assert kw == {"ttl_s": 30.0, "wait_s": 5.0}
        state.claims.append(name)
        if not state.held:
            yield False
            return
        lock = state.locks.setdefault(name, asyncio.Lock())
        async with lock:
            yield True

    async def indexed(org: str) -> set[str]:
        return set(state.indexed) if org == ORG else set()

    monkeypatch.setattr(store, "fetch_group", fetch_group)
    monkeypatch.setattr(store, "groups_of_org", groups_of_org)
    monkeypatch.setattr(store, "write_group", write_group)
    monkeypatch.setattr(repo_groups, "listing_gates", listing_gates)
    monkeypatch.setattr(repos, "listing_gates", listing_gates)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(repo_groups, "scope_refusal", scope_refusal)
    monkeypatch.setattr(groups, "scope_refusal", scope_refusal)
    monkeypatch.setattr(repo_groups, "_indexed", indexed)
    monkeypatch.setattr(leases, "holding", holding)
    return state


def _stored(state: SimpleNamespace, name: str, *members: str, version: int = 10, **kw: Any) -> None:
    now = naive_utc_now()
    state.rows[(ORG, name)] = GroupRecord(
        org=ORG,
        repo_group=name,
        members=members,
        description=kw.get("description", ""),
        created_at=now,
        updated_at=now,
        is_deleted=kw.get("is_deleted", False),
        version=version,
    )


async def _list(member: str = "", org: str = ORG) -> list[dict[str, Any]]:
    out = await repo_groups.handle_code_repo_group_list(
        CodeRepoGroupListInput(org=org, member=member)
    )
    return [g.model_dump() for g in out.groups]


async def _set(name: str, *members: str, **kw: Any) -> Any:
    return await repo_groups.handle_code_repo_group_set(
        CodeRepoGroupSetInput(org=kw.pop("org", ORG), repo_group=name, members=list(members), **kw)
    )


async def _delete(name: str, org: str = ORG) -> Any:
    return await repo_groups.handle_code_repo_group_delete(
        CodeRepoGroupDeleteInput(org=org, repo_group=name)
    )


# list


async def test_a_reader_of_every_member_sees_the_whole_group(world) -> None:
    _stored(world, "checkout", "orders", "billing", description="the checkout path")
    with acting_as(BOB):
        (group,) = await _list()
    assert group["members"] == ["orders", "billing"] and group["readable"] is True
    assert group["unreadable"] == [] and group["hidden_members"] == 0
    assert group["description"] == "the checkout path" and group["version"] == 10
    assert group["maintainer"] is False  # a viewer
    with acting_as(ALICE):
        (group,) = await _list()
    assert group["maintainer"] is True


async def test_a_partial_reader_sees_the_members_it_may_request_and_a_count(world) -> None:
    _stored(world, "everything", "orders", "pending", "secret")
    with acting_as(BOB):
        (group,) = await _list()
    assert group["members"] == ["orders", "pending"] and group["unreadable"] == ["pending"]
    assert group["hidden_members"] == 1 and "secret" not in str(group)
    assert group["readable"] is False and group["maintainer"] is False


async def test_a_group_with_no_member_the_caller_reads_is_not_listed(world) -> None:
    _stored(world, "back-office", "ledger", "pending")
    _stored(world, "hidden", "ledger", "secret")
    with acting_as(BOB):
        assert await _list() == []
        assert await _list(member="ledger") == []


async def test_a_member_filter_answers_only_for_a_namespace_the_caller_reads(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    _stored(world, "everything", "orders", "pending", "secret")
    _stored(world, "back-office", "billing", "ledger")
    with acting_as(BOB):
        assert [g["repo_group"] for g in await _list(member="orders")] == [
            "checkout",
            "everything",
        ]
        # pending is request-only and secret hidden: both answer as for no group
        assert await _list(member="pending") == []
        assert await _list(member="secret") == []


async def test_a_caller_of_another_org_lists_nothing(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    with acting_as(EVE):
        assert await _list() == []
    with acting_as(ALICE):
        assert await _list(org="globex") == []


async def test_a_member_no_longer_indexed_is_counted_and_still_needs_a_maintainer(world) -> None:
    _stored(world, "checkout", "orders", "billing", "retired")
    with acting_as(ALICE):
        (group,) = await _list()
    assert group["members"] == ["orders", "billing"] and group["not_indexed"] == 1
    assert group["readable"] is True
    # Alice is not admin on 'retired', so set and delete would refuse her
    assert group["maintainer"] is False
    with acting_as(None):
        (group,) = await _list()
    assert group["maintainer"] is True


async def test_an_undecided_admin_check_lists_the_group_without_the_maintainer_flag(
    world, monkeypatch
) -> None:
    """The flag decides nothing shown, so a grant check that cannot decide is a "no" that
    does not mark the request unverified."""
    _stored(world, "checkout", "orders", "billing")
    asked: list[tuple[str, Role]] = []

    async def undecided(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        asked.append((ns, role))
        return None

    monkeypatch.setattr(authz, "row_reach", undecided)
    request_work.begin()
    with acting_as(ALICE):
        (group,) = await _list()
    assert group["readable"] is True and group["maintainer"] is False
    assert asked == [("orders", Role.ADMIN), ("billing", Role.ADMIN)]
    assert not fail_closed.answered_unverified()


async def test_the_list_answers_the_stored_version_past_a_stale_cache(world) -> None:
    """An edit sends the listed version back as `if_version`, so the list reads the
    table: a cache another replica's edit left stale would answer 409 to the next edit."""
    _stored(world, "checkout", "orders", "billing")
    with acting_as(ALICE):
        (read,) = await _list()
        stale = await groups.org_groups(ORG)
        out = await _set("checkout", "orders", "ledger", if_version=read["version"])
        # A fill that began before the write puts the old list back after it.
        groups._ORG_GROUPS.put(ORG, stale)
        (again,) = await _list()
        await _set("checkout", "orders", "billing", if_version=again["version"])
    assert again["version"] == out.group.version > read["version"]
    assert again["members"] == ["orders", "ledger"]
    assert world.fresh_reads == [ORG, ORG] and len(world.writes) == 2


# list through the transports: each fills an absent `namespace` of a code op


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real transports, auth off, with no event or ledger row written."""
    RecordingCH(strict=False).install(monkeypatch)
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr(mcp_call, "_emit_mcp_event", lambda *a, **k: None)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)


def test_an_unfiltered_list_over_http_answers_groups_without_the_code_namespace(
    world, served, monkeypatch
) -> None:
    """HTTP gives a code op that names no namespace the deployment's code namespace
    (`gates.with_target`): a filter of that name would keep only the groups holding it."""
    _stored(world, "back-office", "billing", "ledger")
    monkeypatch.setattr(settings, "code_namespace", "orders")
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    r = TestClient(app).post("/v1/code.repo_group.list", json={"org": ORG})
    assert r.status_code == 200, r.text
    assert [g["repo_group"] for g in r.json()["groups"]] == ["back-office"]


def test_an_unfiltered_list_over_mcp_answers_groups_without_the_scoped_namespace(
    world, served
) -> None:
    """An MCP code call that names no namespace takes the connection's code scope
    (`apply_code_scope`), as `loom_op` from a checkout does."""
    _stored(world, "back-office", "billing", "ledger")
    call = {"op": "code.repo_group.list", "arguments": {}}
    req = {"id": 1, "method": "tools/call", "params": {"name": "loom_op", "arguments": call}}
    routed, early = mcp_op.route(req, toolset=None, auth=None)
    assert early is None
    scope = set_code_scope(f"{ORG}/orders")
    try:
        out = asyncio.run(mcp_call._call_tool(1, routed["params"], auth=None))
    finally:
        reset_code_scope(scope)
    body = out["result"]["structuredContent"]
    assert [g["repo_group"] for g in body["groups"]] == ["back-office"], out


# set


async def test_an_admin_of_every_member_creates_a_group(world) -> None:
    with acting_as(ALICE):
        out = await _set("checkout", " orders", "billing", "orders", description="pay")
    assert out.created is True and out.added == ["orders", "billing"] and out.removed == []
    assert out.group.members == ["orders", "billing"] and out.group.maintainer is True
    (rec,) = world.writes
    assert rec.members == ("orders", "billing") and rec.description == "pay"
    assert rec.version == out.group.version > 0 and not rec.is_deleted
    # Stamped to the millisecond the table keeps, so the answer is what a read returns.
    assert rec.created_at == rec.updated_at and rec.updated_at.microsecond % 1000 == 0
    assert world.tokens == ["code.repo_group:acme:checkout:0"]
    assert world.claims == ["code.repo_group/acme"]


async def test_a_replace_reports_what_changed_and_keeps_the_creation_time(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    created = world.rows[(ORG, "checkout")].created_at
    with acting_as(ALICE):
        out = await _set("checkout", "billing", "ledger", if_version=10)
    assert out.created is False and out.added == ["ledger"] and out.removed == ["orders"]
    rec = world.rows[(ORG, "checkout")]
    assert rec.created_at == created and rec.version > 10
    assert world.tokens == ["code.repo_group:acme:checkout:10"]


async def test_a_caller_who_does_not_maintain_a_new_member_is_refused(world) -> None:
    with acting_as(CAROL), pytest.raises(AuthInsufficientError) as caught:
        await _set("checkout", "orders", "pending")
    assert str(caught.value) == (
        "code.repo_group.set: you do not maintain these members of repository group "
        "'checkout': pending; ask a maintainer of those repositories to make the change"
    )
    assert caught.value.extra == {
        "repo_group": "checkout",
        "not_maintained": ["pending"],
        "hidden_members": 0,
    }
    assert world.writes == []


async def test_a_viewer_of_every_member_does_not_maintain_them(world) -> None:
    with acting_as(BOB), pytest.raises(AuthInsufficientError) as caught:
        await _set("checkout", "orders", "billing")
    assert caught.value.extra["not_maintained"] == ["orders", "billing"]
    assert world.writes == []


async def test_a_typed_hidden_member_and_a_typed_unknown_one_get_the_same_words(world) -> None:
    """An edit is no way to learn which namespaces exist: a member typed that the caller
    cannot see is named as one it can, in the words an unknown name gets."""
    answers = {}
    for typed in ("secret", "nosuch"):
        with acting_as(CAROL), pytest.raises(AuthInsufficientError) as caught:
            await _set("checkout", "orders", typed)
        answers[typed] = (str(caught.value).replace(typed, "X"), caught.value.extra)
    assert answers["secret"][0] == answers["nosuch"][0]
    assert "not indexed" not in answers["secret"][0]
    assert answers["secret"][1]["not_maintained"] == ["secret"]
    assert answers["nosuch"][1]["not_maintained"] == ["nosuch"]
    assert world.writes == []


async def test_a_stored_member_the_caller_cannot_see_is_counted_not_named(world) -> None:
    _stored(world, "everything", "orders", "secret", "pending")
    with acting_as(CAROL), pytest.raises(AuthInsufficientError) as caught:
        await _set("everything", "orders", "billing", if_version=10)
    assert str(caught.value) == (
        "code.repo_group.set: you do not maintain these members of repository group "
        "'everything': pending, billing; and 1 repository you cannot see; ask a maintainer "
        "of those repositories to make the change"
    )
    assert caught.value.extra["hidden_members"] == 1
    assert world.rows[(ORG, "everything")].members == ("orders", "secret", "pending")


async def test_an_admin_names_only_indexed_namespaces_of_the_org(world) -> None:
    with acting_as(None), pytest.raises(ValidationError) as caught:
        await _set("checkout", "orders", "nosuch", "gone")
    assert str(caught.value) == (
        "code.repo_group.set: not indexed code namespaces of org 'acme': nosuch, gone"
    )
    assert world.writes == []


async def test_a_group_needs_two_distinct_members(world) -> None:
    with acting_as(ALICE), pytest.raises(ValidationError) as caught:
        await _set("checkout", "orders", " orders ", "")
    assert "at least 2 distinct members" in str(caught.value)
    assert world.writes == [] and world.claims == []


async def test_a_caller_of_another_org_cannot_edit_it(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    with acting_as(EVE):
        with pytest.raises(AuthInsufficientError, match="cannot act in org 'acme'"):
            await _set("checkout", "orders", "billing", org=ORG)
        with pytest.raises(AuthInsufficientError, match="cannot act in org 'acme'"):
            await _delete("checkout")
    assert world.writes == [] and world.claims == []


async def test_an_unverifiable_grant_refuses_the_edit_and_marks_the_request(world) -> None:
    world.unverifiable.add("billing")
    request_work.begin()
    with acting_as(ALICE), pytest.raises(AuthInsufficientError) as caught:
        await _set("checkout", "orders", "billing")
    assert caught.value.extra["not_maintained"] == ["billing"]
    assert fail_closed.answered_unverified()
    assert world.writes == []
    world.unverifiable.clear()
    with acting_as(ALICE):
        await _set("checkout", "orders", "billing")
    assert len(world.writes) == 1


@pytest.mark.parametrize(
    ("stored", "if_version", "current"),
    [
        ({"version": 10}, 0, 10),  # 0 creates only
        ({"version": 10}, 9, 10),  # a stale version
        (None, 4, 0),  # no such group
        ({"version": 10, "is_deleted": True}, 10, 0),  # deleted since it was read
    ],
)
async def test_a_stale_if_version_answers_409_with_the_live_version(
    world, stored: dict[str, Any] | None, if_version: int, current: int
) -> None:
    if stored is not None:
        _stored(world, "checkout", "orders", "billing", **stored)
    with acting_as(ALICE), pytest.raises(PreconditionFailedError) as caught:
        await _set("checkout", "orders", "ledger", if_version=if_version)
    assert caught.value.extra["current_version"] == current
    assert world.writes == []


async def test_a_matching_or_absent_if_version_writes(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    with acting_as(ALICE):
        first = await _set("checkout", "orders", "ledger", if_version=10)
        second = await _set("checkout", "orders", "billing")  # no precondition: replaces
        third = await _set("back-office", "billing", "ledger", if_version=0)
    assert first.group.version < second.group.version
    assert third.created is True and len(world.writes) == 3


async def test_a_version_written_at_the_clock_is_one_javascript_reads_exactly(world) -> None:
    """The dashboard parses an answer with `JSON.parse`, which rounds an integer above
    2**53 - 1: the version it sent back as `if_version` would then answer 409."""
    before = time.time_ns() // 1_000
    with acting_as(ALICE):
        created = await _set("checkout", "orders", "billing", if_version=0)
        replaced = await _set("checkout", "orders", "ledger", if_version=created.group.version)
        await _delete("checkout")
    versions = [w.version for w in world.writes]
    assert versions[:2] == [created.group.version, replaced.group.version]
    assert before <= versions[0] < versions[1] < versions[2] <= 2**53 - 1


async def test_a_recreated_group_continues_the_deleted_ones_versions(world) -> None:
    ahead = 2**53 - 3  # ahead of the clock, and within what a JavaScript client reads exactly
    _stored(world, "checkout", "orders", "billing", version=ahead)
    with acting_as(ALICE):
        gone = await _delete("checkout")
        tomb = world.rows[(ORG, "checkout")]
        again = await _set("checkout", "orders", "ledger", if_version=0)
    assert gone.deleted is True and gone.members == ["orders", "billing"]
    assert tomb.is_deleted and tomb.version == ahead + 1
    assert tomb.updated_at.microsecond % 1000 == 0
    assert again.created is True and again.added == ["orders", "ledger"]
    assert again.group.version == ahead + 2 == 2**53 - 1
    assert world.tokens == [
        f"code.repo_group:acme:checkout:{ahead}",
        f"code.repo_group:acme:checkout:{ahead + 1}",
    ]


async def test_an_org_at_the_cap_creates_no_group_but_replaces_one(world) -> None:
    for i in range(MAX_GROUPS_PER_ORG):
        _stored(world, f"g{i:03d}", "orders", "billing")
    with acting_as(ALICE):
        with pytest.raises(ValidationError, match="this org has 200 repository groups"):
            await _set("one-more", "orders", "billing")
        assert world.fresh_reads == [ORG]
        await _set("g000", "orders", "ledger", if_version=10)
    assert [w.repo_group for w in world.writes] == ["g000"]


async def test_of_two_creates_at_the_last_free_group_one_lands_and_one_answers_422(
    world,
) -> None:
    """Every edit of an org takes one claim, so the second create reads the first one's
    row before it checks the cap."""
    for i in range(MAX_GROUPS_PER_ORG - 1):
        _stored(world, f"g{i:03d}", "orders", "billing")
    with acting_as(ALICE):
        results = await asyncio.gather(
            _set("one-more", "orders", "billing"),
            _set("another", "billing", "ledger"),
            return_exceptions=True,
        )
    refused = [r for r in results if isinstance(r, BaseException)]
    assert len(world.writes) == 1 and len(refused) == 1, results
    assert isinstance(refused[0], ValidationError)
    assert "this org has 200 repository groups" in str(refused[0])
    assert world.claims == ["code.repo_group/acme"] * 2


async def test_of_two_edits_from_one_version_one_lands_and_one_answers_409(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    with acting_as(ALICE):
        results = await asyncio.gather(
            _set("checkout", "orders", "ledger", if_version=10),
            _set("checkout", "billing", "ledger", if_version=10),
            return_exceptions=True,
        )
    landed = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, PreconditionFailedError)]
    assert len(landed) == 1 and len(refused) == 1
    assert refused[0].extra["current_version"] == landed[0].group.version
    assert len(world.writes) == 1


async def test_an_edit_held_past_the_wait_answers_503(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    world.held = False
    with acting_as(ALICE):
        with pytest.raises(
            OverloadedError, match="another repository group edit in org 'acme' is in progress"
        ):
            await _set("checkout", "orders", "ledger")
        with pytest.raises(OverloadedError):
            await _delete("checkout")
    assert world.writes == []


# delete


async def test_delete_needs_admin_on_every_stored_member(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    with acting_as(CAROL), pytest.raises(AuthInsufficientError) as caught:
        await _delete("checkout")
    # billing is neither listed to Carol nor typed by her: counted, never named
    assert str(caught.value) == (
        "code.repo_group.delete: you do not maintain 1 repository of repository group "
        "'checkout' that you cannot see; ask a maintainer of those repositories to make the "
        "change"
    )
    assert caught.value.extra["not_maintained"] == [] and caught.value.extra["hidden_members"] == 1
    assert world.writes == []
    with acting_as(ALICE):
        await _delete("checkout")
    assert world.rows[(ORG, "checkout")].is_deleted


async def test_delete_of_a_missing_or_deleted_group_is_404(world) -> None:
    _stored(world, "checkout", "orders", "billing", is_deleted=True)
    with acting_as(ALICE):
        for name in ("checkout", "nosuch"):
            with pytest.raises(NotFoundError) as caught:
                await _delete(name)
            assert str(caught.value) == f"code.repo_group.delete: no repository group {name!r}"
    assert world.writes == []


# groups.authorize, run by every read op given repo_group


async def test_authorize_answers_the_indexed_members_in_stored_order(world) -> None:
    _stored(world, "checkout", "billing", "retired", "orders")
    with acting_as(BOB):
        assert await groups.authorize(ORG, " checkout ", op="code.search") == [
            "billing",
            "orders",
        ]


async def test_authorize_answers_a_missing_group_and_an_unread_one_alike(world) -> None:
    _stored(world, "back-office", "ledger", "pending")
    texts = []
    for name in ("back-office", "nosuch"):
        with acting_as(BOB), pytest.raises(NotFoundError) as caught:
            await groups.authorize(ORG, name, op="code.search")
        texts.append(str(caught.value).replace(name, "X"))
    assert texts[0] == texts[1] == "code.search: no repository group 'X'"


async def test_authorize_refuses_a_partial_reader_and_names_what_to_request(world) -> None:
    _stored(world, "everything", "orders", "pending", "secret", "billing")
    with acting_as(BOB), pytest.raises(AuthInsufficientError) as caught:
        await groups.authorize(ORG, "everything", op="code.search")
    assert str(caught.value) == (
        "code.search: repository group 'everything' has members you cannot read: pending; "
        "and 1 repository you cannot see; ask a maintainer of those repositories for access, "
        "or call again without repo_group (namespaces=[orders, billing] searches the members "
        "you can read)"
    )
    assert caught.value.extra == {
        "repo_group": "everything",
        "request_access": ["pending"],
        "hidden_members": 1,
    }


@pytest.mark.parametrize(
    ("unchecked", "request_access", "hidden"), [(False, ["billing"], 0), (None, [], 1)]
)
async def test_authorize_refuses_a_group_whose_gate_cannot_decide(
    world, unchecked: bool | None, request_access: list[str], hidden: int
) -> None:
    """A gate that cannot decide lists its member request-only or hides it, as
    `code.repos` does, so the group is refused before any read; with no member left
    readable, it answers as for a missing group."""
    _stored(world, "checkout", "orders", "billing")
    _stored(world, "back-office", "billing", "ledger")
    world.unverifiable.add("billing")
    world.unchecked_gate = unchecked
    with acting_as(BOB):
        with pytest.raises(AuthInsufficientError) as caught:
            await groups.authorize(ORG, "checkout", op="code.search")
        with pytest.raises(NotFoundError):
            await groups.authorize(ORG, "back-office", op="code.search")
    assert caught.value.extra["request_access"] == request_access
    assert caught.value.extra["hidden_members"] == hidden


async def test_authorize_suggests_no_more_members_than_one_call_takes(world, monkeypatch) -> None:
    _stored(world, "back-office", "orders", "billing", "ledger", "pending")
    for cap, suggested in ((8, "orders, billing, ledger"), (2, "orders, billing")):
        monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", cap)
        with acting_as(ALICE), pytest.raises(AuthInsufficientError) as caught:
            await groups.authorize(ORG, "back-office", op="code.grep")
        assert str(caught.value).endswith(
            f"(namespaces=[{suggested}] searches the members you can read)"
        )


# the groups field of code.repos and code.index_status


async def test_the_groups_holding_a_namespace_are_in_name_order(world) -> None:
    _stored(world, "zeta", "orders", "billing")
    _stored(world, "alpha", "billing", "orders")
    _stored(world, "mid", "billing", "ledger")
    assert await groups.holding(ORG, "orders") == ["alpha", "zeta"]
    assert await groups.holding_map(ORG) == {
        "billing": ["alpha", "mid", "zeta"],
        "orders": ["alpha", "zeta"],
        "ledger": ["mid"],
    }


async def test_the_groups_holding_a_namespace_are_cached_and_an_edit_drops_them(world) -> None:
    _stored(world, "checkout", "orders", "billing")
    assert await groups.holding(ORG, "ledger") == []
    assert await groups.holding(ORG, "billing") == ["checkout"]
    assert world.cached_fills == 1
    with acting_as(ALICE):
        await _set("back-office", "billing", "ledger")
    assert await groups.holding(ORG, "ledger") == ["back-office"]
    assert world.cached_fills == 2


async def test_a_slow_fill_is_kept_30_s_from_the_start_of_its_read(world, monkeypatch) -> None:
    """A fill whose read spans an edit puts the old list back; it holds for 30 s from the
    start of that read, not from its end, so every replica shows the edit within 30 s."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ttl_cache, "time", clock)
    monkeypatch.setattr(groups, "time", clock)
    fill = store.groups_of_org

    async def slow(org: str, *, fresh: bool = False, ch: Any = None) -> list[GroupRecord]:
        clock.advance(10.0)
        return await fill(org, fresh=fresh, ch=ch)

    monkeypatch.setattr(store, "groups_of_org", slow)
    _stored(world, "checkout", "orders", "billing")
    await groups.org_groups(ORG)
    clock.advance(19.9)
    await groups.org_groups(ORG)
    assert world.cached_fills == 1
    clock.advance(0.2)
    await groups.org_groups(ORG)
    assert world.cached_fills == 2


async def test_code_repos_stamps_readable_rows_and_survives_a_failed_group_read(
    world, monkeypatch
) -> None:
    _stored(world, "checkout", "orders", "billing")
    rows = [
        SimpleNamespace(org=ORG, namespace="orders", readable=True, groups=[]),
        SimpleNamespace(org=ORG, namespace="pending", readable=False, groups=[]),
        SimpleNamespace(org=ORG, namespace="ledger", readable=True, groups=[]),
    ]
    await repos._stamp_groups(rows)
    assert [r.groups for r in rows] == [["checkout"], [], []]

    async def broken(org: str, *, fresh: bool = False, ch: Any = None) -> list[GroupRecord]:
        raise OverloadedError("ClickHouse is busy")

    groups.invalidate(ORG)
    monkeypatch.setattr(store, "groups_of_org", broken)
    for r in rows:
        r.groups = []
    await repos._stamp_groups(rows)
    assert [r.groups for r in rows] == [[], [], []]


async def _index_status(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    """`code.index_status` for `orders`, and the 30 s cached status it answered from, with
    that cache and the state reads stubbed."""
    cached = CodeIndexStatusOutput(repo="", branch="", org=ORG, namespace="orders")

    async def status_cached(cfg: Any, **kw: Any) -> CodeIndexStatusOutput:
        return cached

    async def no_state(org: str, ns: str) -> dict[str, Any]:
        return {}

    async def no_summary(org: str, ns: str, *, published: Any) -> tuple[int, str]:
        return 0, ""

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(index_status, "_repo_status_cached", status_cached)
    monkeypatch.setattr(index_status, "_state_for_status", no_state)
    monkeypatch.setattr(index_status, "symbol_stats_summary_cached", no_summary)
    monkeypatch.setattr(index_status, "unit_risk_summary_cached", no_summary)
    degradations.begin()
    out = await index_status.handle_code_index_status(
        CodeIndexStatusInput(org=ORG, namespace="orders", brief=True)
    )
    return out, cached


async def test_code_index_status_names_the_groups_holding_its_namespace(world, monkeypatch) -> None:
    _stored(world, "zeta", "orders", "billing")
    _stored(world, "alpha", "billing", "orders")
    _stored(world, "mid", "billing", "ledger")
    out, cached = await _index_status(monkeypatch)
    assert out.groups == ["alpha", "zeta"]
    assert cached.groups == []  # the stamp is this call's, not the cached row's
    assert degradations.current() == []


async def test_code_index_status_answers_without_groups_when_the_group_read_fails(
    world, monkeypatch
) -> None:
    async def broken(org: str, *, fresh: bool = False, ch: Any = None) -> list[GroupRecord]:
        raise OverloadedError("ClickHouse is busy")

    _stored(world, "checkout", "orders", "billing")
    monkeypatch.setattr(store, "groups_of_org", broken)
    out, _ = await _index_status(monkeypatch)
    assert out.namespace == "orders" and out.groups == []
    assert [n for n in degradations.current() if n.startswith("code_index: groups_unread")]


# an edit's audit row, as audit.list and erasure.export answer it

EDITED = {
    "org": ORG,
    "repo_group": "everything",
    "members": ["billing", "orders", "pending", "secret"],
    "added": ["secret"],
    "removed": ["ledger"],
    "created": False,
    "deleted": False,
    "version": 12,
}
DELETED = {**EDITED, "members": ["billing", "orders"], "added": [], "removed": [], "deleted": True}


def _audit_row(event: str, subject: dict[str, Any]) -> AuditRow:
    return AuditRow(
        ts=naive_utc_now(),
        event_type=event,
        org=ORG,
        namespace="-",
        actor="alice",
        subject=json.dumps(subject),
        request_id="r-1",
    )


async def _audit_list(monkeypatch: pytest.MonkeyPatch, *rows: AuditRow) -> list[dict[str, Any]]:
    """`audit.list` over `rows`, for a caller whose scope reaches each of them."""
    from server.auth import context

    async def whole(org: str, *, column: str = "namespace") -> context.OrgScopeFilter:
        return context.OrgScopeFilter(accessible=True, where="", params={})

    async def page(org: str, **kw: Any) -> list[AuditRow]:
        return list(rows)

    monkeypatch.setattr(context, "resolve_org_scope", whole)
    monkeypatch.setattr(audit, "get_client", lambda: None)
    monkeypatch.setattr(audit.audit_repo, "list_page", page)
    out = await audit.handle_audit_list(AuditListInput(org=ORG))
    return [json.loads(r.subject) for r in out.rows]


async def test_an_edits_audit_row_names_only_the_members_the_reader_can_list(
    world, monkeypatch
) -> None:
    """Bob reads orders and billing and may request pending: secret and ledger, which
    `code.repos` hides from him, are counted, never named. A row naming no other member
    is answered as stored."""
    rows = (
        _audit_row("code.repo_group.set", EDITED),
        _audit_row("code.repo_group.delete", DELETED),
    )
    with acting_as(BOB):
        edited, deleted = await _audit_list(monkeypatch, *rows)
    assert edited == {
        **EDITED,
        "members": ["billing", "orders", "pending"],
        "added": [],
        "removed": [],
        "hidden_members": 2,
    }
    assert deleted == DELETED
    assert world.gate_calls == 1  # one directory read for the page
    with acting_as(ALICE):
        edited, _ = await _audit_list(monkeypatch, *rows)
    assert edited["removed"] == ["ledger"] and edited["hidden_members"] == 1
    assert "secret" not in str(edited)
    with acting_as(None):
        assert await _audit_list(monkeypatch, *rows) == [EDITED, DELETED]


async def test_a_page_without_an_edit_reads_no_gate(world, monkeypatch) -> None:
    named = {"members": ["secret"], "repo_group": "x"}
    with acting_as(BOB):
        (row,) = await _audit_list(monkeypatch, _audit_row("memory.set", named))
    assert row == named and world.gate_calls == 0


async def test_erasure_export_names_only_the_members_the_reader_can_list(
    world, monkeypatch
) -> None:
    from server.erasure.app import handlers as erasure

    async def by_subject(org: str, needle: str, **kw: Any) -> list[dict[str, Any]]:
        return [_audit_row("code.repo_group.set", EDITED).model_dump()]

    monkeypatch.setattr(erasure.erasure_exports, "export_audit_by_subject_substring", by_subject)
    with acting_as(BOB):
        read, _, _ = await erasure._export_audit_log(
            ORG, "user_id", "u-1", limit=10, shown=erasure.erasure_exports.Shown()
        )
        _events, (row,) = await erasure._as_the_caller_reads(ORG, [], read)
    exported = json.loads(str(row["subject"]))
    assert exported["members"] == ["billing", "orders", "pending"]
    assert exported["hidden_members"] == 2 and "secret" not in str(row)
