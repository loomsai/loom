"""The review rule on the ops the commit check does not hold, and the
table that names what the rule answers every op that writes: each op is in exactly one
of the two tables, a person's call reads no rule, an unread rule refuses, and a
background revision the rule refuses is counted and kept from failing its pass."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context
from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.memory.app import code_renames, review_routes
from server.memory.app.code_link_pass import PassResult
from server.memory.domain import review_policy as rp
from server.operations.registry import ALL_OPERATIONS
from server.workers import pass_context
from tests.unit.test_memory_code_links import (  # noqa: F401 — `world`: a fixture
    _apply,
    _cleared,
    _row,
    world,
)
from tests.unit.test_memory_code_rename_plan import (  # noqa: F401 — `listing`, `writer`: fixtures
    EDITED,
    FILES,
    TEXT,
    _head,
    _read_back,
    listing,
    writer,
)
from tests.unit.test_memory_verify import _token

# The tests read the rule through the store's own read, not the suite's stand-in.
pytestmark = pytest.mark.review_gate

ROUTED = [op for route in rp.ROUTES for op in route.ops]


def test_every_writing_op_is_classified() -> None:
    """Fails for an op that is not read-only and that neither table names: a new
    writing op is judged against the rule before it merges."""
    classified = {*ROUTED, *rp.NO_SHARED_CONTENT}
    missing = sorted(
        op.name for op in ALL_OPERATIONS if not op.read_only and op.name not in classified
    )
    assert missing == [], (
        f"{missing}: name each in review_policy.ROUTES with what the rule answers it, or "
        "in NO_SHARED_CONTENT with why it cannot change what the shared scope serves"
    )


def test_no_op_is_classified_twice_and_every_entry_is_a_registered_op() -> None:
    """Fails for a name in both tables, in two routes, or naming no op that writes."""
    assert sorted(ROUTED) == sorted(set(ROUTED)), "an op is in two routes"
    assert set(ROUTED) & set(rp.NO_SHARED_CONTENT) == set()
    writing = {op.name for op in ALL_OPERATIONS if not op.read_only}
    assert {*ROUTED, *rp.NO_SHARED_CONTENT} - writing == set()
    outcomes = {*rp.ADDS_CONTENT, rp.ADDS_NOTHING, rp.PERSON_ONLY}
    assert {route.outcome for route in rp.ROUTES} == outcomes
    assert all(route.says for route in rp.ROUTES)
    reasons = {rp.OTHER_RECORD, rp.OWN_REVIEW, rp.NOT_SERVED, rp.READS}
    assert set(rp.NO_SHARED_CONTENT.values()) == reasons
    assert rp.route_ops(rp.PERSON_ONLY) == ("knowledge.corrections.apply", "memory.proposal_decide")


def test_the_rules_refusal_is_told_from_any_other_403() -> None:
    """Fails when a 403 for another cause, or another error that carries the reason,
    reads as the rule's refusal: a worker would count it and leave its row."""
    assert rp.refused(AuthInsufficientError(rp.REVIEW_REQUIRED, reason="review_required"))
    assert rp.refused(AuthInsufficientError(rp.GUIDE_REVIEW_REQUIRED, reason="review_required"))
    assert not rp.refused(AuthInsufficientError("not an admin of this namespace"))
    assert not rp.refused(AuthInsufficientError(rp.REVIEW_REQUIRED, reason="not_independent"))
    assert not rp.refused(ValidationError("a 422", reason="review_required"))
    assert not rp.refused(OverloadedError(rp.RULE_UNREAD, retry_after_s=1))
    assert not rp.refused(PermissionError(rp.REVIEW_REQUIRED))


def test_the_unread_rule_is_told_from_any_other_503() -> None:
    """Fails when another 503, or another error that carries the unread rule's text,
    reads as the unread rule: a bulk accept would answer that an item it may have
    written can be sent again."""
    assert rp.unread(OverloadedError(rp.RULE_UNREAD, retry_after_s=1))
    assert not rp.unread(OverloadedError("every pooled connection was busy"))
    assert not rp.unread(AuthInsufficientError(rp.RULE_UNREAD, reason="review_required"))
    assert not rp.unread(RuntimeError(rp.RULE_UNREAD))


class _Namespaces:
    """A counting stand-in for the read of `loom.namespaces`."""

    def __init__(self, rule: str | None = "", fails: bool = False) -> None:
        self.rule, self.fails = rule, fails
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        if self.fails:
            raise RuntimeError("the namespaces table is away")
        if self.rule is None:
            return []
        return [{"namespace": params["namespaces"][0], "review_policy": self.rule}]


def _calling_as(monkeypatch: pytest.MonkeyPatch, auth: Any, ch: _Namespaces) -> None:
    monkeypatch.setattr(context, "current_auth", lambda: auth)
    monkeypatch.setattr(review_routes, "get_client", lambda: ch)


@pytest.mark.asyncio
async def test_a_person_reads_no_rule_on_a_refused_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `refuse_non_person` issues a statement for an actor that begins
    `human:`, or lets a service account past a rule that is on."""
    ch = _Namespaces(rp.INDEPENDENT)
    _calling_as(monkeypatch, _token("alice"), ch)
    await review_routes.refuse_non_person("o", "ns")
    assert ch.statements == []

    for auth in (_token("bot", sa=True), None):  # a service account, and no identity
        _calling_as(monkeypatch, auth, ch := _Namespaces(rp.INDEPENDENT))
        with pytest.raises(AuthInsufficientError) as refused:
            await review_routes.refuse_non_person("o", "ns")
        assert refused.value.message == rp.REVIEW_REQUIRED
        assert refused.value.extra == {"reason": "review_required"}
        ((sql, params),) = ch.statements  # one point read, of a replica that has the rule
        assert "FROM loom.namespaces FINAL" in sql
        assert "select_sequential_consistency = 1" in sql
        assert params == {"org": "o", "namespaces": ["ns"], "n": 1}

    _calling_as(monkeypatch, _token("bot", sa=True), _Namespaces(rp.INDEPENDENT))
    with pytest.raises(AuthInsufficientError) as guide:
        await review_routes.refuse_non_person("o", "ns", text=rp.GUIDE_REVIEW_REQUIRED)
    assert guide.value.message == rp.GUIDE_REVIEW_REQUIRED and rp.refused(guide.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["", None], ids=["off", "no-row"])
async def test_a_route_is_open_where_the_rule_is_off_or_the_namespace_has_no_row(
    monkeypatch: pytest.MonkeyPatch, rule: str | None
) -> None:
    """Fails when a service account is refused in a namespace whose rule is off, or in
    one with no registry row."""
    _calling_as(monkeypatch, _token("bot", sa=True), ch := _Namespaces(rule))
    await review_routes.refuse_non_person("o", "ns")
    assert len(ch.statements) == 1


@pytest.mark.asyncio
async def test_an_unparseable_rule_refuses_the_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a stored value this build does not know reads as off."""
    _calling_as(monkeypatch, _token("bot", sa=True), _Namespaces("a-later-word"))
    with pytest.raises(AuthInsufficientError):
        await review_routes.refuse_non_person("o", "ns")


@pytest.mark.asyncio
async def test_a_failed_rule_read_refuses_the_route_with_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a route goes on to its write with the rule unread."""
    _calling_as(monkeypatch, _token("bot", sa=True), _Namespaces(fails=True))
    with pytest.raises(OverloadedError) as unread:
        await review_routes.refuse_non_person("o", "ns")
    assert unread.value.status_code == 503 and unread.value.message == rp.RULE_UNREAD


@pytest.mark.asyncio
async def test_a_code_rename_refused_by_the_rule_keeps_the_text_and_is_counted_once(
    writer: dict[str, Any],  # noqa: F811 — the fixture imported above
) -> None:
    """Fails when the rule's refusal of a rename revision raises (its memory would stay
    due on every pass), is noted as a failure of the pass, is written again inside it,
    or is not counted; and when another 403 is counted as the rule's."""
    link = EDITED | {"memory_id": "m1", "inputs_hash": "inputs"}
    memory = _head("m1", TEXT, namespace="code")
    result = PassResult()
    writer["refusal"] = AuthInsufficientError(rp.REVIEW_REQUIRED, reason="review_required")
    ctx = pass_context.begin("memory_code_links")
    try:
        assert not await code_renames.revise("o", memory, [link], FILES, result)
    finally:
        pass_context.clear()
    # One write, refused: no read back, no link written for a text that was not.
    assert writer["steps"] == ["link", "write"] and writer["written"] == []
    assert _read_back(writer, EDITED) == [("changed", "inputs")]
    assert result.review_required == 1 and result.as_dict()["review_required"] == 1
    assert result.errors == [] and ctx.count == 0

    writer["refusal"] = AuthInsufficientError("the reviser holds no role here")
    with pytest.raises(AuthInsufficientError):
        await code_renames.revise("o", memory, [link], FILES, result)
    assert result.review_required == 1


@pytest.mark.asyncio
async def test_a_link_pass_over_two_hundred_refused_revisions_finishes_and_counts_them(
    world: Any,  # noqa: F811 — the fixture imported above
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two hundred memories due for a rename their links followed, each revision
    refused by the rule at its write. Fails when a refusal stops the pass, is written
    again inside it, is noted as a failure, or leaves its memory due."""
    memories = [f"m{n}" for n in range(200)]
    world.rows.update({mid: _row(mid) for mid in memories})
    world.states.update({mid: ["moved"] for mid in memories})
    written: list[str] = []

    async def refused_write(org: str, namespace: str, memory_id: str, value: str, **kw: Any) -> Any:
        written.append(memory_id)
        raise AuthInsufficientError(rp.REVIEW_REQUIRED, reason="review_required")

    async def nothing(*args: Any, **kw: Any) -> Any:
        return []

    edit = {"start": 0, "end": 5, "old": "claim", "new": "claim"}
    plan = SimpleNamespace(edits=[edit], files=None, sha256="s")
    monkeypatch.setattr(code_renames, "_revisable", lambda org, head, links: True)
    monkeypatch.setattr(code_renames, "_index", nothing)
    monkeypatch.setattr(code_renames, "_plan", lambda memory, index, keeps_links=False: plan)
    monkeypatch.setattr(code_renames.code_rename, "revised", lambda text, edits: "revised")
    monkeypatch.setattr(code_renames, "_relinked", nothing)
    monkeypatch.setattr("server.memory.app.update.revise_as_pipeline", refused_write)

    ctx = pass_context.begin("memory_code_links")
    try:
        result = await _apply()
    finally:
        pass_context.clear()
    assert sorted(written) == sorted(memories)  # each revision is sent once
    assert result.review_required == 200 and result.as_dict()["review_required"] == 200
    assert result.renamed == 0 and result.errors == [] and ctx.count == 0
    # Nothing is kept due for the refusal: every mark is cleared in this pass.
    assert _cleared(world) == sorted(memories)
