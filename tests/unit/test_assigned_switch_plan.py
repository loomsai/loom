"""knowledge.source.worker_assign switching a held source between `namespace` and
`mirrored`: which way the plan goes, what a call that leaves `access` out keeps, the
fleet gate, the retirement each side queues and when, and the `preview_sha256` a
widening is confirmed with."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pydantic
import pytest

from server.core import request_work
from server.core.errors import LoomServerError
from server.identity.app import direct_roles
from server.knowledge.api.models_sources import KnowledgeSourceWorkerAssignPreviewInput
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app import mirrors
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import decode_assigned_source
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.source_retirements import ACCESS_CHANGED
from tests.unit.test_assigned_source import HOME, HOST, _as, _assign, _body, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture

MIRROR = "acl-0123456789abcdef01234567"


@dataclass
class _World:
    """The namespace's live grants, its mirror ('' for none), each full turn asked for,
    and the stale copies `count_stale_lists` answers per source."""

    grants: list[tuple[str, str]] = field(
        default_factory=lambda: [("alice", "reader"), (HOST, "admin")]
    )
    mirror: str = ""
    full: list[KnowledgeSource] = field(default_factory=list)
    stale: int = 0
    cutoffs: list[datetime] = field(default_factory=list)


@pytest.fixture
def world(registry: _Registry, monkeypatch: pytest.MonkeyPatch) -> _World:
    state = _World()

    async def grants(org: str, namespace: str) -> list[tuple[str, str]]:
        return sorted(state.grants)

    async def full(src: KnowledgeSource) -> None:
        state.full.append(src)

    async def live_mirror(org: str, namespace: str) -> str:
        return state.mirror

    async def count_stale_lists(
        org: str, mirror: str, cutoffs: dict[str, datetime], **_: Any
    ) -> dict[str, int]:
        state.cutoffs.extend(cutoffs.values())
        return dict.fromkeys(cutoffs, state.stale)

    monkeypatch.setattr(direct_roles, "namespace_grants", grants)
    monkeypatch.setattr(source_ops, "request_full_turn", full)
    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(registry, "count_stale_lists", count_stale_lists, raising=False)
    return state


def _preview(**changes: Any) -> Any:
    """The preview of the assignment, on a request that may be marked as reading a mirror."""

    async def call() -> Any:
        request_work.begin()
        body = KnowledgeSourceWorkerAssignPreviewInput(**_body(**changes).model_dump())
        with _as(HOST):
            return await assigned.handle_knowledge_source_worker_assign_preview(body)

    return asyncio.run(call())


def _refused(**changes: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as refused:
        _assign(**changes)
    return {"status": refused.value.status_code, **refused.value.to_detail()}


def _mirrored(registry: _Registry, world: _World) -> KnowledgeSource:
    """A source assigned as mirrored whose copies live in the namespace's mirror."""
    world.mirror = MIRROR
    _assign(access="mirrored", permission_lag_bound_s=7200)
    registry.put(registry.rows["notes"].source_id, "page-1", "page-2")
    return registry.rows["notes"]


def test_a_narrowing_switches_at_once_and_retires_the_namespace_copies(
    registry: _Registry, world: _World
) -> None:
    """Fails when a namespace source sent `access: mirrored` is refused, is written
    without the retirement of its namespace copies queued under the namespace, asks for
    no full turn, or is answered without `switch: narrow`."""
    _assign()
    held = registry.rows["notes"]
    registry.put(held.source_id, "page-1", "page-2")
    preview = _preview(access="mirrored")
    assert (preview.switch, preview.copies, preview.preview_sha256) == ("narrow", 2, "")
    out = _assign(access="mirrored")
    assert (out.changed, out.switch) == (True, "narrow")
    row = registry.rows["notes"]
    assert (row.access, row.source_id) == (domain.MIRRORED_ACCESS, held.source_id)
    entry = registry.queue[held.source_id]
    assert (entry.home, entry.reason) == (HOME, ACCESS_CHANGED)
    assert [src.source_id for src in world.full] == [held.source_id]


def test_a_widening_needs_the_hash_of_its_preview(registry: _Registry, world: _World) -> None:
    """Fails when a mirrored source is widened without the preview's hash or with one a
    later grant changed, when the refusals write anything, or when a confirm with the
    current hash does not switch it and queue the retirement of its mirror copies."""
    held = _mirrored(registry, world)
    written = len(registry.written)
    refusal = _refused(access="namespace")
    assert (refusal["status"], refusal["code"], refusal["reason"]) == (
        409,
        "PRECONDITION_FAILED",
        "preview_required",
    )
    preview = _preview(access="namespace")
    assert (preview.switch, preview.copies, preview.readers) == ("widen", 2, 2)
    assert len(preview.preview_sha256) == 64
    world.grants.append(("bob", "reader"))
    refusal = _refused(access="namespace", preview_sha256=preview.preview_sha256)
    assert (refusal["code"], refusal["reason"]) == ("PRECONDITION_FAILED", "preview_changed")
    assert len(registry.written) == written and registry.queue == {}
    again = _preview(access="namespace")
    assert again.preview_sha256 != preview.preview_sha256
    out = _assign(access="namespace", preview_sha256=again.preview_sha256)
    assert (out.changed, out.switch) == (True, "widen")
    assert registry.rows["notes"].access == domain.NAMESPACE_ACCESS
    entry = registry.queue[held.source_id]
    assert (entry.home, entry.reason) == (MIRROR, ACCESS_CHANGED)


@pytest.mark.parametrize("sent", ["é" * 64, "AB" * 32, "ab" * 31])
def test_a_hash_that_is_not_64_lower_case_hex_digits_is_refused_as_invalid(sent: str) -> None:
    """Fails when a `preview_sha256` holding another character, a non-ASCII one included,
    or another length reaches the handler, whose constant-time compare raises on
    non-ASCII text, instead of being refused as invalid input (422)."""
    with pytest.raises(pydantic.ValidationError) as refused:
        _body(access="namespace", preview_sha256=sent)
    assert [error["loc"] for error in refused.value.errors()] == [("preview_sha256",)]


def test_the_hash_holds_while_only_the_counts_move(registry: _Registry, world: _World) -> None:
    """Fails when a copy stored or listed stale between the preview and the confirm
    changes the hash, which would refuse a confirm for no change in who reads."""
    _mirrored(registry, world)
    first = _preview(access="namespace")
    registry.put(registry.rows["notes"].source_id, "page-3")
    world.stale = 3
    second = _preview(access="namespace")
    assert (second.copies, second.access_stale) == (3, 3)
    assert second.preview_sha256 == first.preview_sha256


def test_no_switch_without_access_or_for_a_bound_alone(registry: _Registry, world: _World) -> None:
    """Fails when a mirrored source re-sent without `access`, paused, or with a new bound
    switches, asks for a hash or queues a retirement."""
    _mirrored(registry, world)
    preview = _preview(paused=True)
    assert (preview.switch, preview.preview_sha256) == ("", "")
    assert preview.access_rule.reader_policy == "source_permission_checked"
    out = _assign(paused=True)
    assert (out.changed, out.switch) == (True, "")
    out = _assign(access="mirrored", permission_lag_bound_s=10_800)
    assert (out.changed, out.switch) == (True, "")
    row = registry.rows["notes"]
    assert row.access == domain.MIRRORED_ACCESS
    assert decode_assigned_source(row)[0].permission_lag_bound_s == 10_800
    assert registry.queue == {} and world.full == []


def _preview_refused(**changes: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as refused:
        _preview(**changes)
    return {"status": refused.value.status_code, **refused.value.to_detail()}


def test_a_widening_waits_for_every_process_to_read_one(registry: _Registry, world: _World) -> None:
    """Fails when a widening, or its preview, is taken while a process of the previous
    build runs (one that has not run the gate migration): that build fails the switch's
    retirement entry and offers a turn while the entry waits. Or when a call that
    switches nothing is held back by it, or a refusal writes anything."""
    held = _mirrored(registry, world)
    registry.fleet_behind = {domain.ACCESS_SWITCH_MIGRATION}
    written = len(registry.written)
    for refused in (
        _refused(access="namespace", preview_sha256="ab" * 32),
        _preview_refused(access="namespace"),
    ):
        assert (refused["status"], refused["code"]) == (503, "OVERLOADED")
        assert (refused["reason"], refused["retry_after_s"]) == ("rollout_incomplete", 30)
    assert registry.rows["notes"] == held and registry.queue == {}
    assert len(registry.written) == written and world.full == []
    assert (_assign(paused=True).changed, _preview(paused=True).switch) == (True, "")
    registry.fleet_behind = set()
    out = _assign(access="namespace", preview_sha256=_preview(access="namespace").preview_sha256)
    assert out.switch == "widen"


def test_a_narrowing_waits_for_every_process_to_read_one(
    registry: _Registry, world: _World
) -> None:
    """Fails when a narrowing, or its preview, is taken while a process of the previous
    build runs, which would keep serving the namespace copies it left to every reader."""
    _assign()
    registry.put(registry.rows["notes"].source_id, "page-1")
    registry.fleet_behind = {domain.ACCESS_SWITCH_MIGRATION}
    for refused in (_refused(access="mirrored"), _preview_refused(access="mirrored")):
        assert (refused["status"], refused["code"], refused["reason"]) == (
            503,
            "OVERLOADED",
            "rollout_incomplete",
        )
    assert registry.rows["notes"].access == domain.NAMESPACE_ACCESS and registry.queue == {}


def test_a_switch_waits_for_the_previous_one(registry: _Registry, world: _World) -> None:
    """Fails when a second switch is taken while the first one's copies are being
    retired."""
    _assign()
    registry.put(registry.rows["notes"].source_id, "page-1")
    _assign(access="mirrored")
    written = len(registry.written)
    world.mirror = MIRROR
    refusal = _refused(access="namespace", preview_sha256="ab" * 32)
    assert (refusal["status"], refusal["code"]) == (409, "SOURCE_RETIRING")
    assert len(registry.written) == written


def test_only_the_registrant_switches(registry: _Registry, world: _World) -> None:
    """Fails when another namespace admin's switch is written or its hash is taken."""
    held = _mirrored(registry, world)
    preview = _preview(access="namespace")
    with pytest.raises(LoomServerError) as refused:
        _assign("alice", access="namespace", preview_sha256=preview.preview_sha256)
    assert refused.value.to_detail()["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
    assert registry.rows["notes"] == held and registry.queue == {}


def test_the_audit_names_the_switch_and_never_the_hash(registry: _Registry, world: _World) -> None:
    """Fails when the audit subject leaves the switch out or carries the hash."""
    _assign()
    body = _body(access="mirrored")
    out = _assign(access="mirrored")
    subject = assigned.worker_assign_audit_subject(body, out.model_dump())
    assert (subject["switch"], subject["preview_sha256_sent"]) == ("narrow", False)
    sent = _body(access="namespace", preview_sha256="cd" * 32)
    subject = assigned.worker_assign_audit_subject(sent, {**out.model_dump(), "switch": "widen"})
    assert subject["preview_sha256_sent"] is True
    assert "cd" * 32 not in repr(subject)
