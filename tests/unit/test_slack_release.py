"""The release leg's verdicts on a `slack` source's deferred removals
(`server.knowledge.app.slack_release`): `store_deleted` always removes; `channel_change`
keeps a document only when its channel was read again after the change was seen."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import document_state, hold_release, slack_release
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import KnowledgeSource

ORG, NS, TEAM, CID = "acme", "eng", "T0123ABCD", "C0123ABCD"
T0 = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
URI = f"slack://{TEAM}/{CID}/1733234567.000100"


def _removal(rid: str = "r1", uri: str = URI) -> Removal:
    return Removal(
        removal_id=rid,
        kind="privacy",
        cause="channel_change",
        state="deferred",
        source_name="eng-slack",
        item_type="slack_thread",
        item_time=None,
        hold_ids=(1,),
        pass_id="p",
        source_uri=uri,
    )


def _source(read_from: datetime, *, kind: str = "slack", active: bool = True) -> KnowledgeSource:
    item = {"type": "channel", "id": CID, "read_from": read_from.isoformat()}
    return KnowledgeSource(ORG, NS, "eng-slack", kind, "id-1", items=[item], active=active)


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entry: dict[str, Any] = {}
        self.states_error: Exception | None = None
        self.heads: dict[str, document_state.HeadFacts] = {
            URI: document_state.HeadFacts(0, False, None, "-", "d1", 1, {}, ())
        }
        self.heads_error: Exception | None = None
        self.reads = 0
        self.source_id = ""
        monkeypatch.setattr(slack_release.sources_store, "read_states", self.read_states)
        monkeypatch.setattr(slack_release.document_state, "head_facts", self.head_facts)

    async def read_states(self, org: str, ns: str, sources: dict[str, str]) -> dict[str, Any]:
        self.reads += 1
        if self.states_error is not None:
            raise self.states_error
        [(name, source_id)] = sources.items()
        self.source_id = source_id
        detail = {"slack_channels": {CID: self.entry}} if self.entry else {}
        return {name: {"state_value": "", "detail": json.dumps(detail)}}

    async def head_facts(self, org: str, ns: str, keys: Any) -> dict[str, Any]:
        if self.heads_error is not None:
            raise self.heads_error
        return {k: self.heads[k] for k in keys if k in self.heads}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def _verdict(src: KnowledgeSource | None, *records: Removal) -> dict[str, str]:
    return dict(asyncio.run(slack_release.channel_change(src, list(records or [_removal()]))))


def test_store_deleted_removes_every_record_without_reading_anything(world: _World) -> None:
    records = [_removal("a"), _removal("b")]
    for src in (_source(T0), None):
        assert asyncio.run(slack_release.store_deleted(src, records)) == {
            "a": "remove",
            "b": "remove",
        }
    assert world.reads == 0


def test_a_channel_still_private_is_removed(world: _World) -> None:
    world.entry = {"read_from": T0.isoformat(), "status": "channel_private"}
    world.entry["stopped_at"] = (T0 + timedelta(hours=1)).isoformat()
    assert _verdict(_source(T0)) == {"r1": "remove"}
    assert world.source_id == "id-1"  # the state written for this source


def test_a_channel_read_again_after_the_change_keeps_a_live_document(world: _World) -> None:
    again = T0 + timedelta(days=2)
    world.entry = {"read_from": T0.isoformat(), "status": "channel_private"}
    world.entry["stopped_at"] = (T0 + timedelta(hours=1)).isoformat()
    assert _verdict(_source(again)) == {"r1": "cancel"}
    world.heads[URI] = world.heads[URI]._replace(deleted=True)
    assert _verdict(_source(again)) == {"r1": "remove"}
    del world.heads[URI]
    assert _verdict(_source(again)) == {"r1": "remove"}
    world.heads_error = RuntimeError("down")
    assert _verdict(_source(again)) == {"r1": "keep"}


@pytest.mark.parametrize(
    "case", ["private_again", "no_stopped_at", "not_in_items", "inactive", "none", "gdrive"]
)
def test_without_proof_the_document_is_removed(world: _World, case: str) -> None:
    again = T0 + timedelta(days=2)
    stopped = again + timedelta(hours=1) if case == "private_again" else T0
    world.entry = {"read_from": T0.isoformat(), "status": "ok", "stopped_at": stopped.isoformat()}
    if case == "no_stopped_at":
        world.entry["stopped_at"] = ""
    src: KnowledgeSource | None = _source(again)
    record = _removal()
    if case == "not_in_items":
        record = _removal(uri=f"slack://{TEAM}/C0999ZZZZ/1733234567.000100")
    elif case == "inactive":
        src = _source(again, active=False)
    elif case == "none":
        src = None
    elif case == "gdrive":
        src = _source(again, kind="gdrive")
    assert _verdict(src, record) == {"r1": "remove"}


def test_an_unread_sync_state_keeps_every_record(world: _World) -> None:
    world.states_error = RuntimeError("down")
    assert _verdict(_source(T0), _removal("a"), _removal("b")) == {"a": "keep", "b": "keep"}


def test_both_evaluators_are_registered_for_slack() -> None:
    assert "server.knowledge.app.slack_release" in hold_release.EVALUATOR_MODULES
    hold_release.load_evaluators()
    src = _source(T0)
    assert hold_release.evaluator_for(src, "store_deleted") is slack_release.store_deleted
    assert hold_release.evaluator_for(src, "channel_change") is slack_release.channel_change
