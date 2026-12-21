"""`speaker_documents.rewrite_document`: one rewrite through the knowledge write funnel,
as the head's writer, unguarded but checked against the version read, audited only when
the funnel stored it.

A defect these fail on: an `expected_revision` that makes a participant-only plan store
nothing, a write over a newer version, an audit row for a write that stored nothing, a
revision guessed instead of read from the answer, and a rewrite whose title or text
still holds a removed turn's words, and a removed author left in `source_author` or in
their `author:` tag.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from server.core.pg_lease import PublicationPending
from server.erasure.domain import scopes
from server.erasure.domain import speaker_match as sm
from server.knowledge.api.models_knowledge import KnowledgeUpsertOutput
from server.knowledge.app import speaker_documents
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import card_tags
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import BEN, DEMO, NS, ORG, SHIP

URI = "zoom://acme/meetings/planning"
MEETING = "meeting_transcript"


def _answer(*, written: bool, revision: int) -> KnowledgeUpsertOutput:
    return KnowledgeUpsertOutput(
        doc_id="d",
        chunks_created=1,
        chunks_superseded=1,
        embedding_model="m",
        embedding_dim=4,
        outcome="published" if written else "unchanged",
        revision=revision,
        written=written,
    )


class Funnel:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple[Any, dict[str, Any]]] = []
        self.audited: list[dict[str, Any]] = []

    async def upsert(self, body: Any, **kw: Any) -> KnowledgeUpsertOutput:
        self.calls.append((body, kw))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def emit_many(self, event: str, **kw: Any) -> None:
        self.audited.extend({"event": event, **s} for s in kw["subjects"])


@pytest.fixture
def funnel(monkeypatch: pytest.MonkeyPatch) -> Funnel:
    f = Funnel(_answer(written=True, revision=3))
    monkeypatch.setattr(speaker_documents.writes, "handle_knowledge_upsert", f.upsert)
    monkeypatch.setattr(speaker_documents.audit, "emit_many", f.emit_many)
    return f


def _ana() -> sm.HashedPerson:
    return sm.HashedPerson.of_scope(ORG, scopes.parse_speaker_scope(sw.stored(sw.request())))


async def _rewrite(d: Any) -> speaker_documents.Rewritten:
    m = sm.match_turn_map(_ana(), d.turn_map, d.text, selected=None)
    return await speaker_documents.rewrite_document(
        ORG, NS, d, m, None, erasure_id=sw.ERASURE_ID, actor="human:ada"
    )


async def test_the_rewrite_is_unguarded_checked_against_the_version_read_and_audited(
    funnel: Funnel,
) -> None:
    d = sw.meeting(URI, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    r = await _rewrite(d)
    assert (r.written, r.conflict, r.revision, r.turns_removed) == (True, False, 3, 1)
    [(body, kw)] = funnel.calls
    assert body.expected_revision is None
    assert kw["read_version"] == d.row.version
    assert kw["review_route"] == "internal:erasure"
    assert kw["carry_original"] is False
    assert SHIP not in body.content and PLACEHOLDER in body.content and DEMO in body.content
    assert kw["turn_map"].participants == (BEN,)
    [row] = funnel.audited
    assert row["address_sha256"] == address_sha256(URI)
    assert (row["turns"], row["participants"], row["erasure_id"]) == (1, 1, sw.ERASURE_ID)
    assert URI not in str(row)


async def test_a_silent_attendee_alone_is_stored_with_the_reduced_map(funnel: Funnel) -> None:
    d = sw.meeting(URI, [("Ben Ode", DEMO)])
    r = await _rewrite(d)
    assert r.written
    [(body, kw)] = funnel.calls
    assert body.content == d.text and body.expected_revision is None
    assert kw["turn_map"].participants == (BEN,)
    assert "email:" + sw.EMAIL not in kw["turn_map"].speaker_keys()
    assert [(a["turns"], a["participants"]) for a in funnel.audited] == [(0, 1)]


@pytest.mark.parametrize(
    "answer",
    [HeadMoved("moved"), _answer(written=False, revision=5)],
    ids=["head_moved", "stored_nothing"],
)
async def test_a_write_that_stored_nothing_is_a_conflict_with_no_audit_row(
    funnel: Funnel, answer: Any
) -> None:
    funnel.answer = answer
    r = await _rewrite(sw.meeting(URI, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    assert (r.written, r.conflict) == (False, True)
    assert funnel.audited == []


async def test_a_committed_write_whose_publication_is_pending_is_counted(
    funnel: Funnel,
) -> None:
    funnel.answer = PublicationPending()
    r = await _rewrite(sw.meeting(URI, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], revision=4))
    assert (r.written, r.revision) == (True, 5)
    assert len(funnel.audited) == 1


async def test_a_title_holding_the_removed_words_is_never_written(funnel: Funnel) -> None:
    d = sw.meeting(URI, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], title=SHIP)
    r = await _rewrite(d)
    assert r.leaked and not r.written
    assert funnel.calls == [] and funnel.audited == []


async def test_the_same_words_in_a_kept_turn_are_no_leak(funnel: Funnel) -> None:
    d = sw.meeting(URI, [("Ana Ruiz", SHIP), ("Ben Ode", SHIP)])
    r = await _rewrite(d)
    assert r.written and not r.leaked


# A source that tags its meetings with their author, whose card holds one tag.
_WANTED = card_tags.Wanted(
    admin=("topic:planning",),
    author_types=frozenset({MEETING}),
    prefixes=("created:", "author:"),  # a recording source's
)


def _authored(d: Any, author: str) -> Any:
    """`d` by `author` as a write stamps it (`card_tags.stamp`): tagged with them and the
    card's tag, the card's alone listed in `source_catalog_tags`."""
    meta = {**json.loads(d.row.metadata), "source_author": author, "source_item_type": MEETING}
    tags, metadata = card_tags.stamp(_WANTED, d.row.tags, uri=URI, metadata=meta)
    row = d.row.model_copy(update={"metadata": json.dumps(metadata), "tags": tags})
    return dataclasses.replace(d, row=row)


async def test_a_removed_author_leaves_the_metadata_and_takes_their_tag(funnel: Funnel) -> None:
    d = _authored(sw.meeting(URI, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]), "Ana Ruiz")
    await _rewrite(d)
    [(body, _kw)] = funnel.calls
    assert body.metadata == {
        "ingested_format": "transcript",
        "source_item_type": MEETING,
        "source_catalog_tags": ["topic:planning"],
    }
    assert body.tags == ["source:zoom", "topic:planning"]
    # Their name is in no tag and no metadata value of the stored rewrite: the stamp never
    # listed their tag, so a build that knows nothing of it takes their name off as well.
    assert "Ana Ruiz" not in json.dumps([body.metadata, body.tags])


async def test_a_kept_author_keeps_the_metadata_and_their_tag(funnel: Funnel) -> None:
    d = _authored(sw.meeting(URI, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]), "Ben Ode")
    await _rewrite(d)
    [(body, _kw)] = funnel.calls
    assert body.metadata == {
        "ingested_format": "transcript",
        "source_author": "Ben Ode",
        "source_item_type": MEETING,
        "source_catalog_tags": ["topic:planning"],
    }
    assert body.tags == ["source:zoom", "author:Ben Ode", "topic:planning"]
