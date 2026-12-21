"""`speaker_saga.after_mined`: after a document's decisions are mined, a namespace with
no suppression entry costs one keyed read, a document that is no meeting or chat never
fails its mining over entries that cannot be read, and a held meeting's quoting decisions
are written on its wait row before they are purged, and purged again by key from that row
by each later pass until a purge confirms them."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from server.erasure.app import speaker_entries, speaker_saga
from server.knowledge.app import document_state, speaker_documents
from server.knowledge.app.document_state import HeadFacts

URI = "gdrive://acme/files/f1"


def _facts(metadata: dict[str, Any], *, deleted: bool = False) -> HeadFacts:
    return HeadFacts(1, deleted, None, "-", "d1", 1, metadata, ())


@dataclass
class Reads:
    facts: dict[str, HeadFacts] = field(default_factory=dict)  # what head_facts answers
    heads: list[str] = field(default_factory=list)
    loads: list[str] = field(default_factory=list)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    r = Reads()

    async def head_facts(org: str, ns: str, uris: list[str]) -> dict[str, HeadFacts]:
        r.heads.extend(uris)
        return {u: r.facts[u] for u in uris if u in r.facts}

    async def load_current(org: str, ns: str, uris: list[str]) -> dict[str, Any]:
        r.loads.extend(uris)
        return {}

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(speaker_documents, "load_current", load_current)
    return r


async def test_no_entry_costs_no_head_read(reads: Reads) -> None:
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert reads.heads == []
    assert reads.loads == []


async def _unreadable(org: str, ns: str) -> Any:
    raise RuntimeError("store down")


@pytest.mark.parametrize(
    "facts",
    [
        None,
        _facts({"ingested_format": "markdown"}),
        _facts({"ingested_format": "transcript"}, deleted=True),
    ],
)
async def test_unreadable_entries_never_fail_a_document_that_is_no_live_discussion(
    reads: Reads, monkeypatch: pytest.MonkeyPatch, facts: HeadFacts | None
) -> None:
    monkeypatch.setattr(speaker_entries, "active_entries", _unreadable)
    if facts is not None:
        reads.facts[URI] = facts
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert reads.loads == []


async def test_unreadable_entries_fail_a_meeting(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_entries, "active_entries", _unreadable)
    reads.facts[URI] = _facts({"ingested_format": "transcript"})
    with pytest.raises(speaker_saga.suppression.SuppressionUnreadable):
        await speaker_saga.after_mined("o", "eng", URI)


async def _world(monkeypatch: pytest.MonkeyPatch, *, held: bool) -> tuple[Any, Any]:
    """A held (or unheld) meeting quoting Ana, whose entry keeps her out of `sw.NS`."""
    from server.knowledge.app import suppression
    from tests.unit import speaker_world as sw

    world = sw.World().install(monkeypatch)
    meeting = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    world.add(meeting)
    if held:
        world.holds[(sw.NS, URI)] = (7,)
    decision = sw.decision("k1", URI)
    world.quoting[URI] = [decision]
    world.stored_keys.add(decision.key)
    se = sw.entry_of(sw.stored(sw.request()))

    async def suppressor(org: str, ns: str) -> Any:
        return suppression.Suppressor.of(org, [se])

    async def entry(org: str, ns: str, entry_id: str) -> Any:
        return se if entry_id == se.entry_id else None

    async def head_facts(org: str, ns: str, uris: list[str]) -> dict[str, HeadFacts]:
        return {URI: _facts({"ingested_format": "transcript"})}

    monkeypatch.setattr(suppression, "suppressor", suppressor)
    monkeypatch.setattr(speaker_entries, "entry", entry)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    return world, se


async def test_a_held_meetings_quoting_decision_is_written_on_its_wait_row_before_the_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge deletes the head first: a key it leaves unconfirmed is found again by
    no read, so the wait row names it for the release to purge by key."""
    from server.erasure.store.speaker_items import key_text

    world, se = await _world(monkeypatch, held=True)
    [decision] = world.quoting[URI]
    assert await speaker_saga.after_mined("o", "eng", URI) == 1
    [wait] = world.waits
    assert wait["docs"] == {URI: (7,)}
    assert wait["decision_keys"] == {URI: [key_text(decision.key)]}
    assert wait["suppression_entry"] == se.entry_id and wait["reopen_done"] is True
    assert wait["turns"] == {URI: 1}
    assert world.calls.index("waits") < world.calls.index("purge_decisions")
    assert world.purged_keys == [[decision.key]]
    assert not world.stored_keys


async def test_a_key_left_unconfirmed_fails_the_try_and_the_next_purges_it_by_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first purge deletes the decision's head, so the next mining pass finds it
    again only on the wait row: each pass purges the row's keys until they are confirmed,
    and fails its try until then, so the document is mined again."""
    world, _se = await _world(monkeypatch, held=True)
    [decision] = world.quoting[URI]
    world.unconfirmed.add(decision.key)
    for _ in range(2):
        with pytest.raises(speaker_saga.SpeakerPurgeIncomplete):
            await speaker_saga.after_mined("o", "eng", URI)
    assert world.quoting[URI] == []
    world.unconfirmed.clear()
    assert await speaker_saga.after_mined("o", "eng", URI) == 1
    assert world.purged_keys == [[decision.key]] * 3
    assert not world.stored_keys
    assert len(world.waits) == 1  # only the pass that found the key writes it on the row


async def test_an_unheld_meeting_leaves_its_decisions_to_the_saga(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, _se = await _world(monkeypatch, held=False)
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert world.waits == [] and world.purged_keys == []
