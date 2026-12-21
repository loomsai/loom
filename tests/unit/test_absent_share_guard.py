"""The share guard of `knowledge.source.worker.commit`: a full turn that finds more than
`knowledge_source_absent_share_max` of a source's copies absent from its listing retires
none of them until the subject that assigned the source, or an operator, accepts the
loss for one turn (`knowledge.source.sync_now` with `accept_absent`). The registry, the
lease table and the documents are in memory."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceListInput,
    KnowledgeSourceSyncNowInput,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.unit import test_source_worker_ops as ops
from tests.unit.principals import acting_as, principal
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

# What one commit carries at most: the engine's page of observations.
PAGE = 40
FULL_INTERVAL = 86_400
# Why a commit's `absence_cut` is refused.
UNCHECKED = "absence_cut: only with `done`, where an `absent` observation is accepted"
REPORTED = "absence_cut: not from a turn that reported a copy `absent`"


def _ids(count: int, start: int = 0) -> list[str]:
    return [f"doc-{n:04d}" for n in range(start, start + count)]


def _source(world: ops._World, library: ops._Library, copies: int) -> KnowledgeSource:
    """A `listed` source that holds `copies` copies, as earlier turns uploaded them."""
    src = world.assign(**ops.LISTED)
    for one in _ids(copies):
        library.seed(src.source_id, one)
    return src


def _report(
    claim: str,
    absent: list[str],
    *,
    declared: int | None,
    seq: int = 1,
    gone: tuple[str, ...] = (),
) -> list[Any]:
    """The commits of a turn whose complete listing lacks `absent`, PAGE observations a
    commit. `declared` is the total every commit carries as `counts.absent`; None for an
    engine that declares none. `gone` joins the first commit."""
    counts = {"listed": 7} | ({} if declared is None else {"absent": declared})
    answers = []
    for start in range(0, len(absent), PAGE):
        seen = [{"document_id": one, "kind": "absent"} for one in absent[start : start + PAGE]]
        if start == 0:
            seen = [{"document_id": one, "kind": "gone"} for one in gone] + seen
        answers.append(
            ops._commit(claim, seq, listing="complete", counts=counts, observations=seen)
        )
        seq += 1
    return answers


def _sync_now(auth: Any, **fields: Any) -> Any:
    async def call() -> Any:
        with acting_as(auth):
            return await source_ops.handle_knowledge_source_sync_now(
                KnowledgeSourceSyncNowInput(org=ops.ORG, namespace=ops.HOME, name="notes", **fields)
            )

    return asyncio.run(call())


def _registrant() -> Any:
    return principal("writer", subject=ops.HOST, namespaces=(ops.HOME,))


def _shown(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The source's sync block, as `knowledge.source.list` answers a viewer."""

    async def accepts(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(source_ops, "place_refusal", accepts)

    async def listed() -> Any:
        with acting_as(principal("viewer", subject="vera", namespaces=(ops.HOME,))):
            answer = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ops.ORG, namespace=ops.HOME)
            )
        return answer.sources[0].sync

    return asyncio.run(listed())


def test_a_source_of_1000_that_loses_500_retires_nothing(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when any of the 13 commits that report half of a source's copies absent
    retires a copy, or the state does not record the held total and the copies."""
    src = _source(world, library, 1001)
    claim = ops._claim().claim
    # The sentinel: an observation the guard does not count retires its copy here.
    gone = [{"document_id": "doc-1000", "kind": "gone"}]
    assert ops._commit(claim, 1, observations=gone).retired == 1
    answers = _report(claim, _ids(500), declared=500, seq=2)
    assert len(answers) == 13
    assert [(a.status, a.retired, a.absent_held) for a in answers] == [("ok", 0, 500)] * 13
    assert len(library.copies(src.source_id)) == 1000 and len(library.deletes) == 1
    held = world.detail()
    assert (held["absent_held"], held["copies"]) == (500, 1000)


def test_the_source_stays_ok_and_uploads_go_on_while_held(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a held retirement refuses an upload of the same turn, ends the turn
    with a status other than `ok`, leaves the source unverified, or is not shown to a
    reader of the namespace with the copies it was measured against."""
    src = _source(world, library, 40)
    claim = ops._claim().claim
    (held,) = _report(claim, _ids(30), declared=30)
    assert (held.retired, held.absent_held) == (0, 30)
    assert ops._put(claim, ops._upload("page-new")).status == "stored"
    done = ops._done(claim, 2, counts={"listed": 11, "uploaded": 1, "absent": 30})
    assert (done.status, done.absent_held) == ("ok", 30)
    assert len(library.copies(src.source_id)) == 41
    stamp = ops.START.isoformat()
    sync = _shown(monkeypatch)
    assert (sync.status, sync.reason, sync.verified_at) == ("ok", "", stamp)
    assert (sync.absent_held, sync.copies, sync.last_full_at) == (30, 40, stamp)
    assert sync.removed == 0 and sync.changed == 1
    # Nobody has to act for the source to go on: its next turn starts on schedule.
    world.tick(ops.INTERVAL)
    assert ops._claim().status == "claimed"


@pytest.mark.parametrize(("lost", "held"), [(100, False), (101, True)])
def test_at_the_share_retires(
    world: ops._World, library: ops._Library, lost: int, held: bool
) -> None:
    """Fails when a turn that loses exactly a tenth of the source's copies is held, when
    a later commit of it is measured against the copies its earlier commits left, or when
    one document more is retired."""
    src = _source(world, library, 1000)
    answers = _report(ops._claim().claim, _ids(lost), declared=lost)
    assert len(answers) == 3
    if held:
        assert [(a.retired, a.absent_held) for a in answers] == [(0, lost)] * 3
        assert len(library.copies(src.source_id)) == 1000
        return
    assert [(a.retired, a.absent_held) for a in answers] == [(40, 0), (40, 0), (20, 0)]
    assert len(library.copies(src.source_id)) == 900
    assert world.detail()["absent_held"] == 0


@pytest.mark.parametrize(("copies", "retired"), [(19, 19), (20, 0)])
def test_a_source_under_20_copies_is_not_guarded(
    world: ops._World, library: ops._Library, copies: int, retired: int
) -> None:
    """Fails when a source of 19 copies keeps the copies a full listing lacks, or one of
    20 copies loses 19 of them unasked."""
    src = _source(world, library, copies)
    (answer,) = _report(ops._claim().claim, _ids(19), declared=19)
    assert answer.retired == retired
    assert len(library.copies(src.source_id)) == copies - retired


def test_an_engine_that_declares_no_total_retires_at_most_the_share(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when commits that carry no `counts.absent` retire more than a tenth of the
    source's copies before the rest is held."""
    src = _source(world, library, 1000)
    answers = _report(ops._claim().claim, _ids(500), declared=None)
    assert [a.retired for a in answers] == [40, 40] + [0] * 11
    # What the server has seen so far is the total it holds on.
    assert [a.absent_held for a in answers] == [0, 0, *range(120, 500, 40), 500]
    assert len(library.copies(src.source_id)) == 920
    held = world.detail()
    assert (held["absent_held"], held["copies"]) == (500, 1000)


def test_gone_observations_are_not_counted_and_are_applied(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when documents the source itself confirmed deleted count towards the share,
    or are kept by a commit whose `absent` observations are held."""
    src = _source(world, library, 200)
    claim = ops._claim().claim
    gone = [{"document_id": one, "kind": "gone"} for one in _ids(30)]
    assert ops._commit(claim, 1, observations=gone).retired == 30
    # 17 of the 170 copies left are absent: the share, which 47 would be over.
    (inside,) = _report(claim, _ids(17, 30), declared=17, seq=2)
    assert (inside.retired, inside.absent_held) == (17, 0)
    # A commit over the share applies its `gone` observations and holds the rest.
    (over,) = _report(
        claim, _ids(20, 50), declared=37, seq=3, gone=("doc-0190", "doc-0191", "doc-0192")
    )
    assert (over.retired, over.absent_held) == (3, 37)
    assert len(library.copies(src.source_id)) == 200 - 30 - 17 - 3
    assert world.detail()["retired"] == 50


def test_accept_absent_replaces_a_waiting_request_and_implies_full(world: ops._World) -> None:
    """Fails when an acceptance is dropped because a request already waits, keeps that
    request's stamp, so a turn already running would own it, or starts a turn that does
    not list everything."""
    world.assign(**ops.LISTED)
    ops._done(ops._claim().claim, counts={"listed": 3})
    world.tick(ops.INTERVAL)
    # The sentinel: after a complete full listing a plain request's turn is not full.
    ops._sync_now()
    waiting = world.detail()
    assert (waiting["full"], waiting.get("accept_absent")) == (False, None)
    world.tick(60)
    answer = _sync_now(_registrant(), accept_absent=True)
    assert (answer.name, answer.enabled) == ("notes", True)
    asked = world.detail()
    assert asked["requested_at"] == world.now.isoformat(timespec="microseconds")
    assert asked["requested_at"] != waiting["requested_at"]
    assert (asked["full"], asked["accept_absent"]) == (True, asked["requested_at"])
    assert ops._claim().source.full is True


@pytest.mark.parametrize("ending", ["complete", "error"])
def test_acceptance_holds_for_one_turn_only(
    world: ops._World, library: ops._Library, ending: str
) -> None:
    """Fails when the accepted turn keeps a copy its listing lacks, or when the
    acceptance outlives the turn that started with it, ended complete or with an error,
    and a later turn retires over the share."""
    src = _source(world, library, 40)
    claim = ops._claim().claim
    assert _report(claim, _ids(30), declared=30)[0].retired == 0
    ops._done(claim, 2, counts={"listed": 10, "absent": 30})
    _sync_now(_registrant(), accept_absent=True)
    claim = ops._claim().claim
    if ending == "complete":
        (applied,) = _report(claim, _ids(30), declared=30)
        assert (applied.retired, applied.absent_held) == (30, 0)
        ops._done(claim, 2, counts={"listed": 10, "absent": 30})
        for one in _ids(30, 100):
            library.seed(src.source_id, one)
    else:
        ops._done(claim, 1, listing="partial", error="timeout")
    after = world.detail()
    assert "accept_absent" not in after and "requested_at" not in after
    assert len(library.copies(src.source_id)) == 40
    # The next full turn finds the same share absent, and nobody accepted it.
    world.tick(FULL_INTERVAL)
    turn = ops._claim()
    assert turn.source.full is True
    lost = _ids(30, 100) if ending == "complete" else _ids(30)
    (held,) = _report(turn.claim, lost, declared=30)
    assert (held.retired, held.absent_held) == (0, 30)
    assert len(library.copies(src.source_id)) == 40


def test_an_acceptance_is_read_with_its_own_request_alone(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when a full request written over a waiting acceptance drops it, or when an
    acceptance whose request ended without it being cleared, as a build without the
    guard ends one, is read with a later request and retires over the share."""
    src = _source(world, library, 40)
    _sync_now(_registrant(), accept_absent=True)
    world.tick(5)
    asyncio.run(source_ops.request_full_turn(src))
    asked = world.detail()
    assert asked["requested_at"] == world.now.isoformat(timespec="microseconds")
    assert asked["accept_absent"] == asked["requested_at"]
    # The request ends and its acceptance stays behind; a writer then asks for a sync.
    left = {k: v for k, v in asked.items() if k not in ("requested_at", "full")}
    world.states["notes"]["detail"] = json.dumps(left)
    world.tick(5)
    ops._sync_now(full=True)
    assert world.detail()["accept_absent"] == asked["requested_at"]
    (held,) = _report(ops._claim().claim, _ids(30), declared=30)
    assert (held.retired, held.absent_held) == (0, 30)
    assert len(library.copies(src.source_id)) == 40


def test_only_the_registrant_or_an_operator_may_accept(world: ops._World) -> None:
    """Fails when a writer or an administrator of the namespace who did not assign the
    source records an acceptance, or the subject that assigned it or the deployment's
    operator is refused."""
    world.assign(**ops.LISTED)
    ops._sync_now()  # the sentinel: a writer's plain request is recorded
    waiting = world.detail()
    assert world.state_writes == 1
    for refused in (
        principal("writer", subject="wes", namespaces=(ops.HOME,)),
        principal("admin", subject="ada", namespaces=(ops.HOME,)),
    ):
        with pytest.raises(LoomServerError) as error:
            _sync_now(refused, accept_absent=True)
        assert (error.value.status_code, error.value.to_detail()["code"]) == (
            403,
            "SOURCE_MANAGED_BY_REGISTRANT",
        )
    assert world.detail() == waiting and world.state_writes == 1
    operator = principal("platform_admin", subject="sa:operator", namespaces=())
    for accepted in (_registrant(), operator):
        world.tick(1)
        _sync_now(accepted, accept_absent=True)
        asked = world.detail()
        assert asked["accept_absent"] == world.now.isoformat(timespec="microseconds")
    assert world.state_writes == 3


def test_a_recovered_listing_clears_the_held_count(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a full turn whose listing names every copy again and whose absence
    check ran leaves the held count of the turn before, or when a turn that lists only
    what changed, or a full listing resumed from a checkpoint, which ends with no
    absence check, clears it."""
    _source(world, library, 40)
    claim = ops._claim().claim
    _report(claim, _ids(30), declared=30)
    ops._done(claim, 2, counts={"listed": 10, "absent": 30})
    # A turn that is not full lists no absence, and so says nothing of the held one.
    world.tick(ops.INTERVAL)
    turn = ops._claim()
    assert turn.source.full is False
    ops._done(turn.claim, counts={"listed": 2})
    assert (world.detail()["absent_held"], _shown(monkeypatch).absent_held) == (30, 30)
    world.tick(FULL_INTERVAL)
    for listing in ("partial", "complete"):
        turn = ops._claim()
        assert turn.source.full is True
        ops._done(turn.claim, counts={"listed": 20}, listing=listing)
    assert (world.detail()["absent_held"], _shown(monkeypatch).absent_held) == (30, 30)
    world.tick(FULL_INTERVAL)
    turn = ops._claim()
    assert turn.source.full is True
    ops._done(turn.claim, counts={"listed": 40}, absence_checked=True)
    sync = _shown(monkeypatch)
    assert (world.detail()["absent_held"], sync.absent_held, sync.copies) == (0, 0, 0)


def test_a_listing_that_names_nothing_keeps_the_held_count(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a full turn whose complete listing names no document clears the held
    count of the turn before: a listing that can report no copy absent is no evidence
    that the copies are listed again."""
    _source(world, library, 40)
    claim = ops._claim().claim
    _report(claim, _ids(30), declared=30)
    ops._done(claim, 2, counts={"listed": 10, "absent": 30})
    world.tick(FULL_INTERVAL)
    turn = ops._claim()
    assert turn.source.full is True
    ops._done(turn.claim, counts={"listed": 0})
    sync = _shown(monkeypatch)
    assert (world.detail()["absent_held"], sync.absent_held, sync.copies) == (30, 30, 40)
    # The sentinel: the next full turn, whose listing names documents and whose absence
    # check runs, clears it.
    world.tick(FULL_INTERVAL)
    turn = ops._claim()
    assert turn.source.full is True
    ops._done(turn.claim, counts={"listed": 40}, absence_checked=True)
    assert world.detail()["absent_held"] == 0


def test_a_cut_absence_check_keeps_the_held_count_and_answers_the_acceptance(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a full turn whose complete listing ended with `absence_cut` clears the
    held count, keeps the request that accepts it, or does not show `absence_check` as
    its cut reason until a turn whose check ran ends. A kept request starts the next turn
    at once and full, so a source whose absence check never fits in one turn would run
    full turns back to back, with no back-off and nothing retired: two cut turns in a row
    each answer their acceptance and leave the source due an interval later."""
    src = _source(world, library, 40)
    claim = ops._claim().claim
    _report(claim, _ids(30), declared=30)
    ops._done(claim, 2, counts={"listed": 10, "absent": 30})
    world.tick(FULL_INTERVAL)
    turn = ops._claim()
    assert turn.source.full is True
    ops._done(turn.claim, counts={"listed": 10}, absence_cut=True)
    sync = _shown(monkeypatch)
    assert (world.detail()["absent_held"], sync.absent_held, sync.copies) == (30, 30, 40)
    assert sync.cut_reason == "absence_check"
    for _ in range(2):
        world.tick(1)
        _sync_now(_registrant(), accept_absent=True)
        turn = ops._claim()
        assert (turn.status, turn.source.full) == ("claimed", True)
        answer = ops._done(turn.claim, counts={"listed": 10}, absence_cut=True)
        assert (answer.retired, answer.next_due_s) == (0, ops.INTERVAL)
        after = world.detail()
        assert not after.keys() & {"requested_at", "full", "accept_absent"}
        sync = _shown(monkeypatch)
        assert (after["absent_held"], sync.absent_held, sync.copies) == (30, 30, 40)
        assert sync.cut_reason == "absence_check"
        world.tick(1)
        assert ops._claim().status == "none"
    assert len(library.copies(src.source_id)) == 40
    # The sentinel: an acceptance sent again, whose turn's check runs, retires the copies.
    _sync_now(_registrant(), accept_absent=True)
    turn = ops._claim()
    (applied,) = _report(turn.claim, _ids(30), declared=30)
    assert (applied.retired, applied.absent_held) == (30, 0)
    ops._done(turn.claim, 2, counts={"listed": 10, "absent": 30})
    assert "accept_absent" not in world.detail()
    assert len(library.copies(src.source_id)) == 10
    assert _shown(monkeypatch).cut_reason == ""


@pytest.mark.parametrize("left", ["held", "cut"])
def test_a_listing_whose_absence_check_left_copies_keeps_the_profile_mark(
    world: ops._World, library: ops._Library, left: str
) -> None:
    """Fails when the mark of a changed field profile goes with a complete full listing
    whose absence check left copies made under the earlier profile: the share guard
    holds their retirement, or the turn's time cut the check. The sentinel: the next
    full listing, which names every copy again, clears it."""
    _source(world, library, 40)
    ops._done(ops._claim().claim, counts={"listed": 40}, fields_digest="")
    world.tick(FULL_INTERVAL)
    claim = ops._claim().claim
    ops._commit(claim, 1, counts={"listed": 5}, fields_digest="cd" * 32)
    assert world.detail()["profile_changed"]["from"] == ""
    if left == "held":
        (held,) = _report(claim, _ids(30), declared=30, seq=2)
        assert held.absent_held == 30
        ops._done(claim, 3, counts={"listed": 10, "absent": 30})
    else:
        ops._done(claim, 2, counts={"listed": 10}, absence_cut=True)
    assert world.detail()["profile_changed"]["from"] == ""
    world.tick(FULL_INTERVAL)
    turn = ops._claim()
    assert turn.source.full is True
    ops._done(turn.claim, counts={"listed": 40, "uploaded": 40}, absence_checked=True)
    assert "profile_changed" not in world.detail()


def test_a_rewrite_that_spans_turns_keeps_the_profile_mark_until_an_absence_check_runs(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when the mark of a changed field profile goes with a complete full listing
    whose absence check did not run: the last turn of a listing resumed from a
    checkpoint, which no reader lists whole, as when a worker sends 40 documents a turn
    and 100 are rewritten, or a listing that names no document. A copy such a listing
    did not name keeps what the earlier profile let leave. The sentinel: the next full
    listing, whose check ran, clears it."""
    _source(world, library, 100)
    ops._done(ops._claim().claim, counts={"listed": 100}, fields_digest="", absence_checked=True)
    world.tick(FULL_INTERVAL)
    for listed, listing in ((40, "partial"), (40, "partial"), (20, "complete")):
        turn = ops._claim()
        assert turn.source.full is True
        counts = {"listed": listed, "uploaded": listed}
        ops._done(turn.claim, counts=counts, listing=listing, fields_digest="cd" * 32)
        assert world.detail()["profile_changed"]["from"] == ""
    world.tick(FULL_INTERVAL)
    turn = ops._claim()
    assert turn.source.full is True
    ops._done(turn.claim, counts={"listed": 0}, absence_checked=True)
    assert world.detail()["profile_changed"]["from"] == ""
    world.tick(FULL_INTERVAL)
    turn = ops._claim()
    assert turn.source.full is True
    ops._done(turn.claim, counts={"listed": 100, "unchanged": 100}, absence_checked=True)
    assert "profile_changed" not in world.detail()


def test_absence_cut_is_refused_where_no_absence_check_was_cut(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when `absence_cut` is taken on a commit that is not `done` with a listing an
    `absent` observation is accepted on (`listing: complete`, no `error`, a document
    listed), or from a turn that reported a copy `absent` in that commit or an earlier
    one: such a commit would keep a held count it has no reason to keep."""
    src = _source(world, library, 40)
    _sync_now(_registrant(), accept_absent=True)
    claim = ops._claim().claim
    writes = world.state_writes
    absent = [{"document_id": "doc-0000", "kind": "absent"}]
    for bad, message in (
        ({"done": False}, UNCHECKED),
        ({"listing": "partial"}, UNCHECKED),
        ({"error": "timeout"}, UNCHECKED),
        ({"counts": {"listed": 0}}, UNCHECKED),
        ({"observations": absent}, REPORTED),
    ):
        last = {"done": True, "listing": "complete", "counts": {"listed": 10, "absent": 1}}
        with pytest.raises(LoomServerError) as refused:
            ops._commit(claim, 1, absence_cut=True, **{**last, **bad})
        error = refused.value
        assert (error.status_code, error.to_detail()["message"]) == (422, message), bad
    assert world.state_writes == writes and len(library.copies(src.source_id)) == 40
    # An earlier commit of the turn reported a copy absent.
    (applied,) = _report(claim, _ids(1), declared=1)
    assert applied.retired == 1
    writes, before = world.state_writes, world.detail()
    with pytest.raises(LoomServerError) as refused:
        ops._done(claim, 2, counts={"listed": 10, "absent": 1}, absence_cut=True)
    error = refused.value
    assert (error.status_code, error.to_detail()["message"]) == (422, REPORTED)
    assert (world.state_writes, world.detail()) == (writes, before)
    # The sentinel: the same last commit without the flag ends the turn.
    assert ops._done(claim, 2, counts={"listed": 10, "absent": 1}).status == "ok"
    assert "requested_at" not in world.detail()


@pytest.mark.parametrize("selection", ["selected", "listed"])
def test_absence_cut_is_refused_where_the_listing_runs_no_absence_check(
    world: ops._World, library: ops._Library, selection: str
) -> None:
    """Fails when `absence_cut` is taken from a turn whose listing is no evidence that a
    copy is absent, any turn of a `selected` source or a `listed` source's turn that is
    not full: its engine runs no absence check, so the source would show a cut check that
    never ran."""
    if selection == "listed":
        _source(world, library, 40)
        ops._done(ops._claim().claim, counts={"listed": 10})
        world.tick(ops.INTERVAL)
    else:
        world.assign()
    turn = ops._claim()
    assert turn.source.full is (selection == "selected")
    writes = world.state_writes
    with pytest.raises(LoomServerError) as refused:
        ops._done(turn.claim, counts={"listed": 2}, absence_cut=True)
    error = refused.value
    assert (error.status_code, error.to_detail()["message"]) == (422, UNCHECKED)
    assert world.state_writes == writes
    # The sentinel: the same last commit without the flag ends the turn.
    assert ops._done(turn.claim, counts={"listed": 2}).status == "ok"


def test_the_setting_at_one_turns_the_guard_off(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge_source_absent_share_max` at 1 still holds a retirement, or
    the value a commit applies is not the one set when it is sent."""
    src = _source(world, library, 40)
    claim = ops._claim().claim
    (held,) = _report(claim, _ids(39), declared=39)  # the sentinel: held at the default
    assert (held.retired, held.absent_held) == (0, 39)
    monkeypatch.setattr(settings, "knowledge_source_absent_share_max", 1.0)
    (applied,) = _report(claim, _ids(39), declared=39, seq=2)
    assert (applied.retired, applied.absent_held) == (39, 0)
    assert len(library.copies(src.source_id)) == 1
