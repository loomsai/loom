"""A legal hold on a repository's document set (a `repository` target) and the documents
leg: a retirement the hold keeps back is recorded as a `store_retired` deferral the
retirement queue owns, written once, cancelled by the release leg once the hold is
released, and the next pass retires the document without waiting for a commit.

The leg runs as in `test_repo_documents` (a real git repository, an in-memory document
store); which documents a hold covers is decided by the real `HeldSet` of a hold that
names the repository.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.index import repo_documents as documents_leg
from server.code.domain.index import repo_documents as docs
from server.knowledge.app import document_removals, legal_holds
from server.knowledge.domain.legal_holds import (
    EMPTY,
    HeldSet,
    Hold,
    HoldsUnreadable,
    Target,
    held_set_of,
    repository_record_name,
)
from server.knowledge.domain.removals import RETIREMENT_QUEUE
from tests.unit.test_hold_release_leg import NS as LEG_NS
from tests.unit.test_hold_release_leg import ORG as LEG_ORG
from tests.unit.test_hold_release_leg import Leg, record, run_ns
from tests.unit.test_hold_release_leg import leg as leg  # the fixture
from tests.unit.test_repo_documents import _TREE, NS, ORG, RID, World, _Budget, _uri
from tests.unit.test_repo_documents import world as world  # the fixture

HOLD_NO = 4
NAME = repository_record_name(RID)


class _Covered(set[str]):
    """The addresses a held set covers, as the documents leg's stand-in store asks:
    `uri in world.holds`."""

    def __init__(self, held: HeldSet) -> None:
        super().__init__()
        self.held = held

    def __contains__(self, uri: object) -> bool:
        return isinstance(uri, str) and bool(self.held.covers(None, uri))


def _repository_hold() -> HeldSet:
    """The held set of one active hold that names the repository's document set."""
    at = datetime(2026, 12, 1, tzinfo=UTC)
    hold = Hold(
        org=ORG,
        namespace=NS,
        hold_no=HOLD_NO,
        state="active",
        reason="",
        targets=(Target("repository", RID),),
        placed_by="human:alice@example.com",
        placed_at=at,
        updated_by="human:alice@example.com",
        updated_at=at,
        released_by="",
        released_at=None,
        erased_at=None,
        version=1,
    )
    return held_set_of([hold])


@pytest.fixture
def writes_counted(world: World, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every `defer_restorable` call the leg makes, by its arguments; the hold numbers
    it reads are those of the held set in `world.holds`."""
    calls: list[dict[str, Any]] = []
    stand_in = legal_holds.held_documents

    async def held_documents(org: str, ns: str, uris: Any, **kw: Any) -> dict[str, tuple[int, ...]]:
        if not isinstance(world.holds, _Covered):
            return await stand_in(org, ns, uris, **kw)
        return {u: nos for u in uris if (nos := world.holds.held.covers(None, u))}

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    real = document_removals.defer_restorable

    async def counted(org: str, ns: str, held: dict[str, tuple[int, ...]], **kw: Any) -> int:
        calls.append({"held": dict(held), **kw})
        return await real(org, ns, held, **kw)

    monkeypatch.setattr(document_removals, "defer_restorable", counted)
    return calls


def test_a_repository_target_covers_the_document_set_by_address() -> None:
    held = _repository_hold()
    assert held.covers(None, _uri("docs/runbook.md")) == (HOLD_NO,)
    # a source's document that links the repository is not one of its documents
    assert held.covers(None, f"https://example.com/acme/{RID}") == ()
    assert held.covers(None, docs.address("0123456789", "docs/runbook.md")) == ()
    assert docs.rid_of(_uri("docs/design/storage.md")) == RID
    assert NAME == f"repo:{RID}"


async def test_a_held_retirement_is_recorded_once_and_retired_after_the_release(
    world: World, writes_counted: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a document a repository hold keeps is deleted, when its retirement is
    not recorded (or recorded under a source name, without the hold, or for the sync
    worker's route), when a second comparison records it again, when every pass compares
    while the hold is unchanged, or when the released document waits for a commit."""
    world.commit(_TREE)
    world.option()
    await world.run()
    gone = _uri("docs/runbook.md")
    world.holds = _Covered(_repository_hold())
    world.holds_version = 7
    world.commit({"docs/runbook.md": None})
    with caplog.at_level("INFO", logger=documents_leg.logger.name):
        result = await world.run()
    assert gone in world.docs and not world.retired
    assert f"repo document {gone} kept: legal hold" in caplog.text
    assert result.repo_documents_deferred == 1
    assert world.deferrals == {gone: (NAME, (HOLD_NO,), RETIREMENT_QUEUE, documents_leg.ACTOR)}
    assert [c["cause"] for c in writes_counted] == ["store_retired"]
    assert world.brought.holds_version == 7  # read before the comparison

    # The hold unchanged: no comparison, no second record.
    await world.run()
    assert not world.calls and len(writes_counted) == 1

    # Another commit compares again while the hold still keeps it: no second record.
    world.commit({"src/main.py": "print('again')\n"})
    result = await world.run()
    assert gone in world.docs and len(writes_counted) == 1
    assert result.repo_documents_deferred == 1

    # Released: the hold's version moves, and the next pass retires it at the same head.
    world.holds = _Covered(EMPTY)
    world.holds_version = 8
    result = await world.run()
    assert world.retired == [gone] and gone not in world.docs
    assert result.repo_documents_deferred == 0 and world.brought.holds_version == 0
    await world.run()
    assert not world.calls  # nothing kept: the head row's short cut again


async def test_a_comparison_records_every_kept_document_in_one_write(
    world: World, writes_counted: list[dict[str, Any]]
) -> None:
    """Fails when each kept document reads the namespace's held set or the repository's
    recorded addresses again, is written by a call of its own, or goes unrecorded."""
    world.commit(_TREE)
    world.option()
    await world.run()
    world.holds = _Covered(_repository_hold())
    world.holds_version = 3
    gone = ("README.md", "docs/runbook.md", "docs/design/storage.md")
    world.commit(dict.fromkeys(gone))
    result = await world.run()
    assert result.repo_documents_deferred == 3 and len(world.deferrals) == 3
    assert world.held_set_reads == 1 and world.deferral_reads == 1
    assert [sorted(c["held"]) for c in writes_counted] == [sorted(_uri(p) for p in gone)]


async def test_a_cut_comparison_records_what_it_kept(
    world: World, writes_counted: list[dict[str, Any]]
) -> None:
    """Fails when a comparison its budget cut after a hold kept a retirement leaves the
    retirement unrecorded or moves the head row, or when the next comparison records
    it again."""
    world.commit(_TREE)
    world.option()
    await world.run()
    before = world.brought
    world.holds = _Covered(_repository_hold())
    world.holds_version = 5
    world.commit({"docs/runbook.md": None, "docs/new.md": "# New\n"})
    gone = _uri("docs/runbook.md")
    # One check before the page read, one before the retirement, then the cut before the
    # write.
    result = await world.run(_Budget(units=2))
    assert result.partial and not world.written and world.brought == before
    assert world.deferrals == {gone: (NAME, (HOLD_NO,), RETIREMENT_QUEUE, documents_leg.ACTOR)}

    await world.run()
    assert world.written == [_uri("docs/new.md")] and gone in world.docs
    assert len(writes_counted) == 1 and world.brought.holds_version == 5


async def test_holds_unread_keep_the_document_record_nothing_and_compare_again(
    world: World, writes_counted: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when holds that cannot be read let the delete through, when a record is
    written with no hold numbers to name, or when the head row moves on, so that the
    document waits for another commit once the holds read again."""
    world.commit(_TREE)
    world.option()
    await world.run()
    before = world.brought
    gone = _uri("docs/runbook.md")
    world.holds_unread = True
    world.commit({"docs/runbook.md": None})
    with caplog.at_level("INFO", logger=documents_leg.logger.name):
        result = await world.run()
    assert gone in world.docs and not world.retired
    assert f"repo document {gone} kept: holds unread" in caplog.text
    assert not writes_counted and not world.deferrals
    assert result.repo_documents_deferred == 0 and world.brought == before

    world.holds_unread = False  # readable, and no hold covers it: retired at the same head
    await world.run()
    assert world.retired == [gone] and world.brought.head == world.head


async def test_holds_read_unreadable_after_the_refusal_record_nothing(
    world: World, writes_counted: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the record is written without the hold numbers the refusal had."""
    world.commit(_TREE)
    world.option()
    await world.run()
    world.holds = _Covered(_repository_hold())
    world.holds_version = 2
    world.commit({"docs/runbook.md": None})

    async def unread(*_: Any, **__: Any) -> dict[str, tuple[int, ...]]:
        raise HoldsUnreadable("down")

    read = legal_holds.held_documents
    monkeypatch.setattr(legal_holds, "held_documents", unread)
    result = await world.run()
    assert _uri("docs/runbook.md") in world.docs
    assert result.repo_documents_deferred == 1 and not writes_counted

    # The head row stayed: the next pass compares again and records it.
    monkeypatch.setattr(legal_holds, "held_documents", read)
    await world.run()
    assert [c["held"] for c in writes_counted] == [{_uri("docs/runbook.md"): (HOLD_NO,)}]
    assert world.brought.head == world.head and world.brought.holds_version == 2


def test_the_release_leg_cancels_the_record_once_no_hold_covers_it(leg: Leg) -> None:
    """Fails when the release leg runs a repository record through a source's evaluator
    (no source of that name exists, so it would delete), or lets it go while held."""
    uri = _uri("docs/runbook.md")
    leg.add(record(uri, source=NAME, change_id=RETIREMENT_QUEUE))
    leg.holds[(LEG_ORG, LEG_NS)] = _repository_hold()
    moved, _ = run_ns(leg)
    assert not moved and leg.state(uri) == "deferred"

    leg.holds[(LEG_ORG, LEG_NS)] = EMPTY
    moved, result = run_ns(leg)
    assert moved and result.cancelled == 1 and not leg.deletes
    assert leg.state(uri) == "cancelled" and NAME not in leg.source_reads
