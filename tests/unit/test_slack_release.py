"""The release leg's verdicts on a `slack` source's deferred removals
(`server.knowledge.app.slack_release`): `store_deleted` always removes; `channel_change`
keeps a document only when its channel was read again after the change was seen;
`optout` cancels only while an active Slack source has cleared its reaction;
`credential_revoked` cancels only once the revoked-token clock that wrote the record
stopped."""

from __future__ import annotations

import asyncio
import dataclasses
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
        # The rest of the source's sync state, beside its channel entries.
        self.detail: dict[str, Any] = {}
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
        detail = ({"slack_channels": {CID: self.entry}} if self.entry else {}) | self.detail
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


def test_every_evaluator_is_registered_for_slack() -> None:
    assert "server.knowledge.app.slack_release" in hold_release.EVALUATOR_MODULES
    hold_release.load_evaluators()
    src = _source(T0)
    assert hold_release.evaluator_for(src, "store_deleted") is slack_release.store_deleted
    assert hold_release.evaluator_for(src, "channel_change") is slack_release.channel_change
    assert hold_release.evaluator_for(src, "optout") is slack_release.optout
    assert hold_release.evaluator_for(src, "credential_revoked") is slack_release.credential_revoked


def _optout(
    monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource | None, reaction: str | Exception
) -> tuple[dict[str, str], list[str]]:
    """The verdicts on two opt-out records with the source's controls holding `reaction`
    (or failing with it), and each controls read."""
    from server.knowledge.domain.source_controls import Controls

    reads: list[str] = []

    async def controls_of(s: KnowledgeSource) -> Controls:
        reads.append(s.name)
        if isinstance(reaction, Exception):
            raise reaction
        return Controls(s.source_id, optout_reaction=reaction)

    monkeypatch.setattr(slack_release.source_controls, "controls_of", controls_of)
    records = [dataclasses.replace(_removal(rid), cause="optout") for rid in ("a", "b")]
    return dict(asyncio.run(slack_release.optout(src, records))), reads


@pytest.mark.parametrize(
    ("reaction", "verdict"), [("no_entry_sign", "remove"), ("x", "remove"), ("", "cancel")]
)
def test_an_opt_out_record_is_removed_unless_the_reaction_was_cleared(
    monkeypatch: pytest.MonkeyPatch, reaction: str, verdict: str
) -> None:
    got, reads = _optout(monkeypatch, _source(T0), reaction)
    assert got == {"a": verdict, "b": verdict} and reads == ["eng-slack"]


@pytest.mark.parametrize("case", ["inactive", "none", "gdrive"])
def test_an_opt_out_record_of_a_source_gone_or_of_another_kind_is_removed(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    src = {
        "inactive": _source(T0, active=False),
        "none": None,
        "gdrive": _source(T0, kind="gdrive"),
    }[case]
    got, reads = _optout(monkeypatch, src, "")
    assert got == {"a": "remove", "b": "remove"} and reads == []


def test_unreadable_controls_keep_every_opt_out_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.domain.source_controls import ControlsUnreadable

    got, _ = _optout(monkeypatch, _source(T0), ControlsUnreadable("unread"))
    assert got == {"a": "keep", "b": "keep"}


def _revoked(
    src: KnowledgeSource | None, *, written: datetime | None = T0 + timedelta(days=10)
) -> dict[str, str]:
    records = [
        dataclasses.replace(_removal(rid), cause="credential_revoked", changed_at=written)
        for rid in "ab"
    ]
    return dict(asyncio.run(slack_release.credential_revoked(src, records)))


def test_a_revoked_credential_record_is_removed_while_the_clock_that_wrote_it_runs(
    world: _World,
) -> None:
    world.detail = {"revoked_since": T0.isoformat()}
    assert _revoked(_source(T0)) == {"a": "remove", "b": "remove"}
    assert world.source_id == "id-1"
    # ClickHouse reads the record's time back naive, in UTC; a record without one proves
    # no newer clock.
    naive = (T0 + timedelta(days=10)).replace(tzinfo=None)
    assert _revoked(_source(T0), written=naive) == {"a": "remove", "b": "remove"}
    assert _revoked(_source(T0), written=None) == {"a": "remove", "b": "remove"}


def test_a_revoked_credential_record_is_kept_once_its_clock_stopped(world: _World) -> None:
    world.detail = {"revoked_since": ""}
    assert _revoked(_source(T0)) == {"a": "cancel", "b": "cancel"}
    # Revoked again after the record was written: a newer clock, whose purge hands the
    # document again once that one is due.
    world.detail = {"revoked_since": (T0 + timedelta(days=12)).isoformat()}
    assert _revoked(_source(T0)) == {"a": "cancel", "b": "cancel"}
    naive = (T0 + timedelta(days=10)).replace(tzinfo=None)
    assert _revoked(_source(T0), written=naive) == {"a": "cancel", "b": "cancel"}


def test_an_unread_sync_state_keeps_every_revoked_credential_record(world: _World) -> None:
    world.states_error = RuntimeError("down")
    assert _revoked(_source(T0)) == {"a": "keep", "b": "keep"}


@pytest.mark.parametrize("case", ["inactive", "none", "gdrive"])
def test_a_revoked_credential_record_of_a_source_gone_is_removed(world: _World, case: str) -> None:
    src = {
        "inactive": _source(T0, active=False),
        "none": None,
        "gdrive": _source(T0, kind="gdrive"),
    }[case]
    assert _revoked(src) == {"a": "remove", "b": "remove"} and world.reads == 0
