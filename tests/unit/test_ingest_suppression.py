"""The speaker suppression of an uploaded transcript (`ingest_run`): the conversion drops
the turns of each person a speaker erasure erased in the namespace unless a hold there
covers the document, the publish checks under the source's claim that the entries are
still those it applied and writes the held turns' wait rows ahead of the row, and the map
written later is the one whose text is stored.

A defect these fail on: an upload stored unsuppressed when the entries or holds cannot be
read (it answers 503 and is retried), an entry added between the conversion and the
publish that does not stop the publish, a held upload stored without its wait row, and a
map whose ranges miss the stored text."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.erasure.app import hold_waits, speaker_entries
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import ingest_run, legal_holds
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import transcript_upload
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from tests.unit import speaker_world as sw

URI = "uploads/weekly-planning"
JOB = {"org": sw.ORG, "namespace": sw.NS, "source_uri": URI}


def _converted() -> tuple[transcript_upload.Converted, str]:
    d = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    return transcript_upload.Converted(d.text, d.turn_map, turns=2, blank=0), d.row.title


class Store:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entry = sw.entry_of(sw.stored(sw.request()))
        self.entries: tuple[Any, ...] | Exception = (self.entry,)
        self.ids: frozenset[str] | Exception = frozenset({self.entry.entry_id})
        self.holds: dict[str, tuple[int, ...]] | Exception = {}
        self.waits: list[dict[str, Any]] = []

        async def active_entries(org: str, ns: str) -> tuple[Any, ...]:
            if isinstance(self.entries, Exception):
                raise self.entries
            return self.entries

        async def entry_ids(org: str, ns: str) -> frozenset[str]:
            if isinstance(self.ids, Exception):
                raise self.ids
            return self.ids

        async def held_set(org: str, ns: str) -> HeldSet:
            if isinstance(self.holds, Exception):
                raise self.holds
            return HeldSet({}, self.holds)

        async def held_documents(
            org: str, ns: str, uris: list[str], *, held: HeldSet | None = None
        ) -> dict[str, tuple[int, ...]]:
            assert not isinstance(self.holds, Exception)
            return {u: self.holds[u] for u in uris if u in self.holds}

        async def record_waits(org: str, ns: str, erasure_id: str, *a: Any, **kw: Any) -> int:
            self.waits.append({"namespace": ns, "erasure_id": erasure_id, **kw})
            return 1

        monkeypatch.setattr(speaker_entries, "active_entries", active_entries)
        monkeypatch.setattr(speaker_entries, "entry_ids", entry_ids)
        monkeypatch.setattr(legal_holds, "held_set", held_set)
        monkeypatch.setattr(legal_holds, "held_documents", held_documents)
        monkeypatch.setattr(hold_waits, "record_waits", record_waits)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    return Store(monkeypatch)


async def test_the_conversion_drops_the_persons_turns(store: Store) -> None:
    c, title = _converted()
    kept, _ = await ingest_run._suppressed(JOB, c, title)
    assert kept.result.entries == (store.entry.entry_id,) and kept.result.dropped == 1
    assert sw.SHIP not in kept.result.item.text and sw.DEMO in kept.result.item.text
    assert kept.hold_ids == () and kept.applied == {store.entry.entry_id}


async def test_a_held_upload_keeps_the_turns_for_the_release(store: Store) -> None:
    store.holds = {URI: (4,)}
    c, title = _converted()
    kept, _ = await ingest_run._suppressed(JOB, c, title)
    assert kept.hold_ids == (4,) and kept.result.kept_for_holds == 1
    assert kept.result.item.text == c.text


@pytest.mark.parametrize(
    "unreadable", ["entries", "holds"], ids=["entries unreadable", "holds unreadable"]
)
async def test_an_upload_is_never_converted_unsuppressed(store: Store, unreadable: str) -> None:
    if unreadable == "entries":
        store.entries = RuntimeError("store down")
    else:
        store.holds = HoldsUnreadable("down")
    c, title = _converted()
    with pytest.raises(BackendUnavailableError) as e:
        await ingest_run._suppressed(JOB, c, title)
    assert e.value.status_code == 503


async def test_the_publish_writes_the_held_turns_wait_row_ahead_of_the_row(store: Store) -> None:
    store.holds = {URI: (4,)}
    c, title = _converted()
    kept, _ = await ingest_run._suppressed(JOB, c, title)
    await ingest_run._suppression_unchanged(JOB, kept)
    [wait] = store.waits
    assert wait["suppression_entry"] == store.entry.entry_id and wait["turns"] == {URI: 1}


async def test_an_entry_added_after_the_conversion_stops_the_publish(store: Store) -> None:
    c, title = _converted()
    kept, _ = await ingest_run._suppressed(JOB, c, title)
    store.ids = frozenset({store.entry.entry_id, "sx_000000000001"})
    with pytest.raises(BackendUnavailableError, match="a speaker erasure started"):
        await ingest_run._suppression_unchanged(JOB, kept)
    assert store.waits == []


async def test_entries_unreadable_at_the_publish_stop_it(store: Store) -> None:
    c, title = _converted()
    kept, _ = await ingest_run._suppressed(JOB, c, title)
    store.ids = RuntimeError("store down")
    with pytest.raises(BackendUnavailableError) as e:
        await ingest_run._suppression_unchanged(JOB, kept)
    assert e.value.status_code == 503


async def test_the_later_map_is_the_one_whose_text_is_stored(store: Store) -> None:
    c, title = _converted()
    item = (await ingest_run._suppressed(JOB, c, title))[0].result.item
    assert await ingest_run._stored_map(JOB, item.text, c, item) == item.turn_map
    # A hold kept the turns at the publish, and was released since.
    assert await ingest_run._stored_map(JOB, c.text, c, item) == c.turn_map
    other = await ingest_run._stored_map(JOB, "a text neither gives", c, item)
    assert other.time_precision == "section" and other.turns == ()


async def test_an_upload_is_never_published_past_an_unreadable_keep_out(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The content test reads the entries that erased the upload's address whole: a read
    that fails answers 503 and the job is retried, never published unchecked."""

    async def down(org: str, ns: str, at: str) -> tuple[Any, ...]:
        raise RuntimeError("store down")

    monkeypatch.setattr(speaker_entries, "erased_whole_at", down)
    c, title = _converted()
    with pytest.raises(BackendUnavailableError) as e:
        await ingest_run._refuse_kept_out(JOB, title, c.text)
    assert e.value.status_code == 503


async def test_a_transcripts_keep_out_test_applies_the_list_its_conversion_read(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a transcript upload reads the entries that erased its address again
    after its conversion read the whole list, or goes on with a version an entry holds:
    the person's turn is dropped, and the kept turn still writes her email."""
    d = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", "Questions go to ana@acme.com")])
    c = transcript_upload.Converted(d.text, d.turn_map, turns=2, blank=0)
    store.entries = (
        dataclasses.replace(
            store.entry,
            added=frozenset({address_sha256(URI)}),
            forms=frozenset({person_hash(sw.ORG, "form", "ana@acme.com")}),
        ),
    )

    async def original(job: dict[str, Any]) -> bytes:
        return b""

    async def read_again(*_: Any) -> tuple[Any, ...]:
        raise AssertionError("the entries that erased the address were read again")

    monkeypatch.setattr(ingest_run, "_original", original)
    monkeypatch.setattr(ingest_run, "_converted", lambda job, data: (c, d.row.title))
    monkeypatch.setattr(speaker_entries, "erased_whole_at", read_again)
    with pytest.raises(ingest_run.JobFailed) as e:
        await ingest_run._parse_transcript(JOB)
    assert e.value.code == "suppressed" and store.entry.entry_id in str(e.value)
