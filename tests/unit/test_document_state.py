"""`head_states`: the heads of a namespace's shared documents by address, for a reader
that holds a stored reference to a document.

A deleted head is returned and marked. An address with no row, one whose head belongs to
one user and a withheld copy of an assigned source are all absent. Copy stamps that
cannot be read fail the read of a copy address. The addresses are read where their last
write is, one statement for each list a parameter carries, and a statement that fails
fails the read.
"""

from __future__ import annotations

import functools
from typing import Any

import pytest

from server.core import ch_params
from server.core.ch import sequential_reads_var
from server.knowledge.app import copy_freshness, document_state
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.app.document_state import HeadState
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentHead

ORG, NS = "acme", "team"
SHA = "a" * 64
# Two assigned sources: one verified within the bound, one past it.
FRESH, STALE = "0f7f3f0e-5a4b-4c58-9d0f-6f1f6a2f1c01", "0f7f3f0e-5a4b-4c58-9d0f-6f1f6a2f1c02"
SERVED_COPY = f"source-doc:{FRESH}:handbook.md"
WITHHELD_COPY = f"source-doc:{STALE}:handbook.md"
HELD = {
    "kb/live.md": DocumentHead(20, SHA, "-", 1, False),
    "kb/deleted.md": DocumentHead(30, SHA, "-", 1, True),
    "kb/unhashed.md": DocumentHead(40, "", "-", 1, False),
    # One user's document under an address a shared reference names.
    "kb/personal.md": DocumentHead(50, SHA, "u-7", 1, False),
    SERVED_COPY: DocumentHead(55, SHA, "-", 1, False),
    WITHHELD_COPY: DocumentHead(60, SHA, "-", 1, False),
}


class _Store:
    """The store's head read over `HELD`: the lists it was asked, and how."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, fail_on: int = 0, *, unread: bool = False
    ) -> None:
        self.asked: list[list[str]] = []
        self.stamp_reads = 0
        self.fail_on = fail_on
        self.unread = unread
        monkeypatch.setattr(documents_repo, "document_heads", self.document_heads)
        monkeypatch.setattr(copy_freshness, "withheld", self.withheld)

    async def withheld(self, org: str, namespaces: Any, **_: Any) -> Withheld:
        """The sources past the bound, or, with `unread`, what a failed stamps read
        answers: every copy address of the namespace left out."""
        assert (org, list(namespaces)) == (ORG, [NS])
        self.stamp_reads += 1
        if self.unread:
            return Withheld(unread=frozenset({NS}))
        return Withheld(pairs=frozenset({(NS, STALE)}))

    async def document_heads(
        self, org: str, namespace: str, uris: list[str], *, deleted: bool = False, **_: Any
    ) -> dict[str, DocumentHead]:
        # Deleted heads are asked for, where the document's last write is.
        assert (org, namespace, deleted) == (ORG, NS, True)
        assert sequential_reads_var.get() is True
        self.asked.append(list(uris))
        if len(self.asked) == self.fail_on:
            raise ConnectionError("the store did not answer")
        return {uri: HELD[uri] for uri in uris if uri in HELD}


async def test_only_shared_heads_are_returned_and_a_deleted_one_is_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one user's document, a withheld copy or an address with no row is
    returned, when a deleted head is dropped or unmarked, or when an address is read
    twice."""
    store = _Store(monkeypatch)
    keys = [*HELD, "kb/absent.md", "kb/live.md"]
    assert await document_state.head_states(ORG, NS, keys) == {
        "kb/live.md": HeadState(20, SHA, False),
        "kb/deleted.md": HeadState(30, SHA, True),
        "kb/unhashed.md": HeadState(40, "", False),
        SERVED_COPY: HeadState(55, SHA, False),
    }
    # One statement, of the distinct addresses a read serves.
    (asked,) = store.asked
    assert asked == sorted({*HELD, "kb/absent.md"} - {WITHHELD_COPY})
    assert sequential_reads_var.get() is False


async def test_unread_copy_stamps_fail_the_read_of_a_copy_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when stamps that cannot be read answer a copy address as one that holds
    nothing, which a caller reads as a deleted document, or when addresses that are no
    copy's read the stamps or fail with them."""
    store = _Store(monkeypatch, unread=True)
    with pytest.raises(copy_freshness.StampsUnread):
        await document_state.head_states(ORG, NS, ["kb/live.md", SERVED_COPY])
    # No head is read once the stamps are unread.
    assert (store.stamp_reads, store.asked) == (1, [])

    plain = _Store(monkeypatch, unread=True)
    assert await document_state.head_states(ORG, NS, ["kb/live.md", "kb/absent.md"]) == {
        "kb/live.md": HeadState(20, SHA, False)
    }
    assert plain.stamp_reads == 0


async def test_the_addresses_are_read_in_lists_and_a_failed_list_fails_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when addresses past one parameter's size are sent in one statement, when
    the lists are not read one after the other, or when a statement that fails
    answers the heads the earlier lists read. No address asks nothing."""
    monkeypatch.setattr(
        document_state.ch_params, "chunks", functools.partial(ch_params.chunks, limit=40)
    )
    store = _Store(monkeypatch)
    found = await document_state.head_states(ORG, NS, list(HELD))
    assert len(store.asked) > 1 and sorted(found) == sorted(
        ["kb/deleted.md", "kb/live.md", "kb/unhashed.md", SERVED_COPY]
    )
    assert [uri for part in store.asked for uri in part] == sorted(set(HELD) - {WITHHELD_COPY})

    failing = _Store(monkeypatch, fail_on=2)
    with pytest.raises(ConnectionError):
        await document_state.head_states(ORG, NS, list(HELD))
    assert len(failing.asked) == 2

    empty = _Store(monkeypatch)
    assert await document_state.head_states(ORG, NS, []) == {}
    assert empty.asked == []


async def test_head_facts_answer_every_owners_head_and_mark_a_deleted_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one user's head or a deleted one is dropped, when the metadata is not
    read from its stored text, or when an address with no row answers."""
    from datetime import UTC, datetime

    asked: list[list[str]] = []
    gone = datetime(2026, 2, 1, tzinfo=UTC)
    rows = {
        "kb/live.md": {
            "source_uri": "kb/live.md",
            "version": 20,
            "superseded_at": None,
            "user_id": "-",
            "doc_id": "d1",
            "revision": 3,
            "metadata": '{"ingested_format": "transcript"}',
            "tags": ["source:drive"],
        },
        "kb/personal.md": {
            "source_uri": "kb/personal.md",
            "version": 30,
            "superseded_at": gone.isoformat(),
            "user_id": "u-7",
            "doc_id": "d2",
            "revision": 1,
            "metadata": "not json",
            "tags": [],
        },
    }

    async def head_facts(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        assert (org, namespace) == (ORG, NS) and sequential_reads_var.get() is True
        asked.append(list(uris))
        return {u: rows[u] for u in uris if u in rows}

    monkeypatch.setattr(documents_repo, "head_facts", head_facts)
    found = await document_state.head_facts(ORG, NS, [*rows, "kb/absent.md", "kb/live.md"])
    assert asked == [["kb/absent.md", "kb/live.md", "kb/personal.md"]]
    assert set(found) == {"kb/live.md", "kb/personal.md"}
    live, personal = found["kb/live.md"], found["kb/personal.md"]
    assert (live.deleted, live.user_id, live.revision) == (False, "-", 3)
    assert live.metadata == {"ingested_format": "transcript"} and live.tags == ("source:drive",)
    assert (personal.deleted, personal.superseded_at, personal.user_id) == (True, gone, "u-7")
    assert personal.metadata == {}
    assert await document_state.head_facts(ORG, NS, []) == {}
