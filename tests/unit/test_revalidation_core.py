"""The revalidation pass at the end of a sync turn (`server/knowledge/app/revalidation.py`),
run over a fake page reader and a revalidator registered for a test kind. The revalidator
writes through a local stub with the native write's call shape `(src, turn, doc)`, its
answers (`written`, `refused:taken_or_excluded`) and the refusals it lets through
(`ChecksRequiredError`, `ValidationError`), mapped as the sync maps them per item.

A defect these fail on: a pass that hands young or unselected copies, more than the
setting allows, or copies out of the previous rotation's order; a cursor that skips a copy
the revalidator never reached, or holds on one whose write was refused; a gone or moved
copy retired; a pass after a failed turn, for a mirror or for a kind with no revalidator;
a failure that moves the rotation or fails the turn; a budget store outage in the pass
that reaches the turn's scope; a key a later build adds to the rotation dropped; a page of
retired addresses read as the end; a read of another source's copies."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.clients import upstream_draw
from server.code.app.index.pass_budget import PassBudget
from server.core import upstream_budget
from server.core.errors import ChecksRequiredError, ValidationError
from server.core.upstream_budget import Declared
from server.knowledge.app import revalidation, source_draw, source_sync
from server.knowledge.app.revalidation import (
    Moved,
    RevalidateResult,
    RevalidationCopy,
    RevalidationRun,
)
from server.knowledge.domain.document_gate import HeldDocument
from server.knowledge.domain.revalidation import PAGE, SCAN_PAGES, Rotation, iso
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.observability import metrics
from server.settings import Settings, settings
from tests.unit.upstream_budget_fake import FakeBudgets

ORG, NS, KIND = "acme", "handbook", "test-kind"
TAG = "source:policies"
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
# The test kind's documented rate: ten calls of burst, then one every 1,000 s, past the
# sync scope's longest wait.
RATE = Declared(rps=0.001, burst=10)
Where = tuple[str, str, str]


def _uri(i: int) -> str:
    return f"https://docs.example.com/p/{i:05d}"


class _Pages:
    """The live copies `store.revalidation_page` reads, by (org, namespace, tag), and
    addresses whose copy was retired after the address read (named, never answered)."""

    def __init__(self) -> None:
        self.copies: dict[Where, dict[str, dict[str, Any]]] = {}
        self.retired: dict[Where, set[str]] = {}
        self.reads: list[tuple[Where, str]] = []

    def add(
        self, i: int, *, written: datetime, where: Where = (ORG, NS, TAG), **metadata: str
    ) -> None:
        uri = _uri(i)
        meta = {"ingested_from": f"item-{i}", "source_revision": "r1", **metadata}
        self.copies.setdefault(where, {})[uri] = {
            "source_uri": uri,
            "file_id": meta["ingested_from"],
            "revision": "r1",
            "link": uri,
            "ingested_at": written.replace(tzinfo=None),  # as ClickHouse answers a DateTime
            "metadata": json.dumps({**meta, "source_page_count": 3}),
        }

    async def page(
        self, org: str, namespace: str, tag: str, after: str, limit: int, *, ch: Any = None
    ) -> tuple[list[dict[str, Any]], str]:
        where = (org, namespace, tag)
        self.reads.append((where, after))
        live = self.copies.get(where, {})
        uris = sorted(u for u in {*live, *self.retired.get(where, set())} if u > after)[:limit]
        if not uris:
            return [], ""
        return [live[u] for u in uris if u in live], uris[-1]


class _Writes:
    """The kind's write path, as the native write is called: `(src, turn, doc)`."""

    def __init__(self) -> None:
        self.calls: list[tuple[KnowledgeSource, source_sync.TurnResult, dict[str, str]]] = []
        self.answers: dict[str, Any] = {}  # item id -> an answer, or an error to raise

    async def __call__(
        self, src: KnowledgeSource, turn: source_sync.TurnResult, doc: dict[str, str]
    ) -> str:
        self.calls.append((src, turn, doc))
        answer = self.answers.get(doc["id"], "written")
        if isinstance(answer, Exception):
            raise answer
        return str(answer)


@dataclass
class _Revalidator:
    """A test kind's revalidator: re-reads each copy (`outcomes` by item id: `changed`,
    `gone`, a `Moved`, else unchanged), ends rate limited after `stop_after` copies or
    when a draw is refused or the budget store does not answer, and keeps every list it
    was handed."""

    write: _Writes
    kind: str = KIND
    admits: Callable[[RevalidationCopy], bool] = lambda copy: True
    outcomes: dict[str, Any] = field(default_factory=dict)
    stop_after: int | None = None
    draws: bool = False
    raises: Exception | None = None
    handed: list[list[RevalidationCopy]] = field(default_factory=list)

    def selects(self, copy: RevalidationCopy) -> bool:
        return self.admits(copy)

    async def revalidate(
        self, src: KnowledgeSource, copies: Sequence[RevalidationCopy], run: RevalidationRun
    ) -> RevalidateResult:
        self.handed.append(list(copies))
        if self.raises is not None:
            raise self.raises
        out = RevalidateResult()
        for i, copy in enumerate(copies):
            if run.cut_by():
                out.stopped = "deadline"
                break
            if i == self.stop_after:
                out.stopped = "rate_limited"
                break
            if self.draws:
                try:
                    await upstream_draw.draw(documented=RATE)
                except (upstream_draw.BudgetDenied, upstream_budget.Unavailable):
                    out.stopped = "rate_limited"
                    break
            outcome = self.outcomes.get(copy.file_id)
            if outcome == "gone":
                out.gone.append(copy.file_id)
            elif isinstance(outcome, Moved):
                out.moved.append(outcome)
            elif outcome == "changed":
                await self._write(src, run.turn, copy, out)
            else:
                out.checked += 1
        return out

    async def _write(
        self,
        src: KnowledgeSource,
        turn: source_sync.TurnResult,
        copy: RevalidationCopy,
        out: RevalidateResult,
    ) -> None:
        """One changed child record, its write's refusals mapped as the sync maps them."""
        f = {"id": copy.file_id, "modifiedTime": copy.revision}
        try:
            answer = await self.write(src, turn, {"id": copy.file_id, "uri": copy.source_uri})
        except ChecksRequiredError as e:
            source_sync.hold_for_checks(f, turn, e)
            out.skipped += 1
            return
        except ValidationError as e:
            source_sync.give_up(f, turn, f"write_refused:{e.to_detail().get('code')}")
            out.skipped += 1
            return
        if answer == "written":
            out.checked += 1
            out.changed += 1
        else:
            out.skipped += 1


class _Counter:
    def __init__(self) -> None:
        self.added: dict[str, int] = {}

    def add(self, n: int, attributes: dict[str, str]) -> None:
        assert attributes["kind"] == KIND
        self.added[attributes["outcome"]] = self.added.get(attributes["outcome"], 0) + n


@dataclass
class _World:
    pages: _Pages
    write: _Writes
    counter: _Counter
    retired: list[str]
    clock: list[datetime]

    def at(self, when: datetime) -> None:
        self.clock[0] = when


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World(_Pages(), _Writes(), _Counter(), [], [NOW])
    monkeypatch.setattr(revalidation, "_REGISTRY", {})
    monkeypatch.setattr(revalidation.store, "revalidation_page", w.pages.page)
    monkeypatch.setattr(revalidation, "_now", lambda: w.clock[0])
    monkeypatch.setattr(metrics, "_revalidation", w.counter)
    monkeypatch.setattr(settings, "knowledge_revalidate_items_per_pass", 1000)
    monkeypatch.setattr(settings, "knowledge_revalidate_age_days", 7)
    monkeypatch.setattr(settings, "knowledge_source_sync_max_pass_seconds", 600)

    async def retire(src: KnowledgeSource, uri: str) -> bool:
        w.retired.append(uri)
        return True

    monkeypatch.setattr(source_sync, "retire", retire)
    return w


def _source(**kw: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG, namespace=NS, name="policies", kind=KIND, source_id="id-policies", **kw
    )


def _pass(left: int = 40) -> source_sync.Pass:
    started = time.monotonic()
    return source_sync.Pass(budget=PassBudget(started, started + 600), left=left)


def _registered(w: _World, **kw: Any) -> _Revalidator:
    rv = _Revalidator(w.write, **kw)
    revalidation.register(rv)
    return rv


async def _phase(
    state: dict[str, str] | None = None,
    *,
    src: KnowledgeSource | None = None,
    turn: source_sync.TurnResult | None = None,
    run: source_sync.Pass | None = None,
) -> tuple[source_sync.TurnResult, dict[str, str]]:
    """One pass from `state`, and the state the turn records: the entry it wrote over
    the stored one, or the stored one."""
    state = state if state is not None else {"detail": "{}"}
    turn = turn or source_sync.TurnResult()
    await revalidation.run_phase(src or _source(), state, run or _pass(), turn)
    detail = json.loads(state["detail"])
    if revalidation.STATE_KEY in turn.kind_state:
        detail[revalidation.STATE_KEY] = turn.kind_state[revalidation.STATE_KEY]
    return turn, {"detail": json.dumps(detail)}


def _entry(state: dict[str, str]) -> dict[str, Any]:
    return json.loads(state["detail"])[revalidation.STATE_KEY]


def _handed(rv: _Revalidator, n: int = -1) -> list[str]:
    return [c.source_uri for c in rv.handed[n]]


def _with_previous(**previous: Any) -> dict[str, str]:
    return {"detail": json.dumps({revalidation.STATE_KEY: asdict(Rotation(**previous))})}


async def test_a_pass_hands_at_most_the_setting_oldest_checked_first(world: _World) -> None:
    # 2,500 copies written long ago. The previous rotation passed the first 1,800 ten days
    # ago and the last 700 two days ago: those 700 are not due.
    for i in range(2500):
        world.pages.add(i, written=NOW - timedelta(days=30))
    state = _with_previous(
        previous_rotation_started_at=iso(NOW - timedelta(days=11)),
        previous_rotation_ended_at=iso(NOW - timedelta(days=2)),
        previous_marks=[
            [_uri(1799), iso(NOW - timedelta(days=10))],
            [_uri(2499), iso(NOW - timedelta(days=2))],
        ],
    )
    rv = _registered(world)
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(1000)]
    world.at(NOW + timedelta(minutes=15))
    _, state = await _phase(state)
    # The rest of the copies due, in the previous rotation's order, then the pass stops
    # at the first copy checked within the age.
    assert _handed(rv) == [_uri(i) for i in range(1000, 1800)]
    entry = _entry(state)
    assert entry["after"] == _uri(1799) and entry["last"]["checked"] == 800
    world.at(NOW + timedelta(minutes=30))
    reads = len(world.pages.reads)
    await _phase(state)
    assert len(rv.handed) == 2  # nothing is due
    assert len(world.pages.reads) == reads + 1  # one page read finds that out


async def test_a_copy_written_within_the_age_waits_and_the_rotation_goes_on(
    world: _World,
) -> None:
    for i in range(10):
        world.pages.add(i, written=NOW - timedelta(days=1 if i % 3 == 0 else 30))
    rv = _registered(world)
    _, state = await _phase()
    assert _handed(rv) == [_uri(i) for i in range(10) if i % 3]
    entry = _entry(state)
    # The whole source was read: the rotation ended, started and ended by this pass.
    assert entry["previous_rotation_ended_at"] == iso(NOW) and entry["after"] == ""
    assert entry["rotation_started_at"] == "" and entry["previous_marks"] == [[_uri(9), iso(NOW)]]


async def test_only_copies_the_revalidator_selects_are_handed(world: _World) -> None:
    for i in range(6):
        world.pages.add(
            i, written=NOW - timedelta(days=30), source_state="open" if i % 2 else "closed"
        )
    rv = _registered(world, admits=lambda copy: copy.metadata.get("source_state") == "open")
    await _phase()
    assert _handed(rv) == [_uri(1), _uri(3), _uri(5)]
    # The copy carries the metadata's string values, never another type.
    copy = rv.handed[-1][0]
    assert copy.file_id == "item-1" and "source_page_count" not in copy.metadata
    assert copy.written_at == NOW - timedelta(days=30)


async def test_a_changed_child_record_is_written_through_the_kinds_write_path(
    world: _World,
) -> None:
    for i in range(3):
        world.pages.add(i, written=NOW - timedelta(days=30))
    _registered(world, outcomes={"item-1": "changed"})
    src = _source()
    turn, state = await _phase(src=src)
    [(called_src, called_turn, doc)] = world.write.calls
    assert called_src is src and called_turn is turn
    assert doc == {"id": "item-1", "uri": _uri(1)}
    assert _entry(state)["last"] == {
        "pass": "complete",
        "checked": 3,
        "changed": 1,
        "skipped": 0,
        "gone": 0,
        "moved": 0,
    }
    assert world.counter.added == {"checked": 3, "changed": 1}


async def test_a_refused_write_counts_as_skipped_and_the_cursor_passes_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_revalidate_items_per_pass", 3)
    for i in range(6):
        world.pages.add(i, written=NOW - timedelta(days=30))
    rv = _registered(world, outcomes={"item-1": "changed"})
    world.write.answers["item-1"] = "refused:taken_or_excluded"
    _, state = await _phase()
    entry = _entry(state)
    assert entry["after"] == _uri(2)
    last = entry["last"]
    assert (last["checked"], last["skipped"], last["gone"]) == (2, 1, 0)
    assert world.counter.added == {"checked": 2, "skipped": 1}
    assert world.retired == []
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(3), _uri(4), _uri(5)]


@pytest.mark.parametrize(
    "refusal",
    [
        ChecksRequiredError([HeldDocument(_uri(1), "billing", 2, "missing", 0, 0, 0, "0" * 64)]),
        ValidationError("the document is too large"),
    ],
)
async def test_a_held_or_invalid_write_counts_as_skipped_and_never_holds_the_rotation(
    world: _World, monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    monkeypatch.setattr(settings, "knowledge_revalidate_items_per_pass", 3)
    for i in range(6):
        world.pages.add(i, written=NOW - timedelta(days=30))
    rv = _registered(world, outcomes={f"item-{i}": "changed" for i in range(6)})
    world.write.answers["item-1"] = refusal
    turn, state = await _phase()
    entry = _entry(state)
    assert entry["last"]["pass"] == "complete" and entry["last"]["gone"] == 0
    assert (entry["last"]["checked"], entry["after"]) == (2, _uri(2))
    assert world.counter.added == {"checked": 2, "changed": 2, "skipped": 1}
    # Recorded in the turn as the sync records a held or refused write of that item.
    held, given_up = "item-1" in turn.checks_held, "item-1" in turn.waits
    assert held != given_up
    _, state = await _phase(state)
    assert _handed(rv)[0] == _uri(3)


async def test_a_gone_or_moved_copy_is_kept_on_a_complete_pass(world: _World) -> None:
    for i in range(4):
        world.pages.add(i, written=NOW - timedelta(days=30))
    moved = Moved("item-2", "https://docs.example.com/p/renamed")
    _registered(world, outcomes={"item-1": "gone", "item-2": moved})
    turn, state = await _phase()
    entry = _entry(state)
    assert entry["last"] == {
        "pass": "complete",
        "checked": 2,
        "changed": 0,
        "skipped": 0,
        "gone": 1,
        "moved": 1,
    }
    assert world.counter.added == {"checked": 2, "gone": 1, "moved": 1}
    assert world.retired == [] and turn.removed == 0
    assert {_uri(1), _uri(2)} <= world.pages.copies[(ORG, NS, TAG)].keys()
    # The cursor passed them: the rotation reached the end.
    assert entry["previous_marks"][-1][0] == _uri(3)


async def test_a_stopped_pass_moves_the_cursor_over_what_the_revalidator_reached(
    world: _World,
) -> None:
    for i in range(10):
        world.pages.add(i, written=NOW - timedelta(days=30))
    rv = _registered(world, stop_after=3)
    _, state = await _phase()
    entry = _entry(state)
    assert entry["after"] == _uri(2) and entry["last"]["pass"] == "partial"
    assert world.counter.added == {"checked": 3, "partial": 1}
    rv.stop_after = None
    world.at(NOW + timedelta(minutes=15))
    await _phase(state)
    assert _handed(rv)[0] == _uri(3)


async def test_a_stop_before_the_first_copy_leaves_the_cursor_where_it_was(
    world: _World,
) -> None:
    for i in range(4):
        world.pages.add(i, written=NOW - timedelta(days=30))
    rv = _registered(world, stop_after=0)
    _, state = await _phase()
    entry = _entry(state)
    assert (entry["after"], entry["marks"]) == ("", [])
    assert entry["rotation_started_at"] == iso(NOW)
    rv.stop_after = None
    await _phase(state)
    assert _handed(rv)[0] == _uri(0)


async def test_a_budget_that_refuses_ends_the_pass_partial(world: _World) -> None:
    for i in range(20):
        world.pages.add(i, written=NOW - timedelta(days=30))
    rv = _registered(world, draws=True)
    _, state = await _phase()
    entry = _entry(state)
    assert entry["last"]["pass"] == "partial" and entry["last"]["checked"] == 10
    assert entry["after"] == _uri(9)
    assert len(rv.handed[0]) == 20


async def test_a_budget_store_outage_ends_the_pass_and_never_the_turn(
    world: _World, upstream_budgets: FakeBudgets
) -> None:
    """The store stops answering after the turn's own calls: the pass ends partial in a
    scope of its own, and the turn's scope, where an outage ends the turn
    `upstream_budget_unavailable`, never learns of it."""
    for i in range(4):
        world.pages.add(i, written=NOW - timedelta(days=30))
    rv = _registered(world, draws=True)
    src, run = _source(), _pass()
    with source_draw.sync_scope(src, deadline=source_sync._pass_end(run)) as turn_draws:
        await upstream_draw.draw()  # the turn's own call, answered
        upstream_budgets.down = True
        turn, state = await _phase(src=src, run=run)
    assert not turn_draws.unavailable and turn.status == "ok"
    entry = _entry(state)
    assert entry["last"]["pass"] == "partial" and entry["after"] == ""
    assert world.counter.added == {"partial": 1} and len(rv.handed) == 1


async def test_a_turn_whose_budget_store_failed_runs_no_pass(
    world: _World, upstream_budgets: FakeBudgets
) -> None:
    """A kind's handler swallowed the store's failure: the turn ends
    `upstream_budget_unavailable`, so no pass runs, even with the store back."""
    world.pages.add(0, written=NOW - timedelta(days=30))
    rv = _registered(world)
    src, run = _source(), _pass()
    with source_draw.sync_scope(src, deadline=source_sync._pass_end(run)):
        upstream_budgets.down = True
        with pytest.raises(upstream_budget.Unavailable):
            await upstream_draw.draw()
        upstream_budgets.down = False
        turn, _ = await _phase(src=src, run=run)
    assert world.pages.reads == [] and rv.handed == [] and turn.kind_state == {}


async def test_the_pass_reads_nothing_when_the_setting_is_zero(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_revalidate_items_per_pass", 0)
    world.pages.add(0, written=NOW - timedelta(days=30))
    rv = _registered(world)
    turn, _ = await _phase()
    assert world.pages.reads == [] and rv.handed == [] and turn.kind_state == {}


async def test_a_turn_that_did_not_end_ok_runs_no_pass(world: _World) -> None:
    world.pages.add(0, written=NOW - timedelta(days=30))
    rv = _registered(world)
    turn = source_sync.TurnResult()
    turn.fail("failed", "http_500")
    await _phase(turn=turn)
    assert world.pages.reads == [] and rv.handed == [] and turn.kind_state == {}


async def test_a_pass_whose_bounds_are_reached_runs_no_pass(world: _World) -> None:
    world.pages.add(0, written=NOW - timedelta(days=30))
    rv = _registered(world)
    turn, _ = await _phase(run=_pass(left=0))
    assert world.pages.reads == [] and rv.handed == [] and turn.kind_state == {}


async def test_a_mirrored_source_runs_no_pass(world: _World) -> None:
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="drive",
        kind="gdrive",
        source_id="id-drive",
        access=MIRRORED_ACCESS,
        mirror="acl-0123456789abcdef01234567",
    )
    assert source_sync._mirrored(src)
    rv = _registered(world, kind="gdrive")
    turn, _ = await _phase(src=src)
    assert world.pages.reads == [] and rv.handed == [] and turn.kind_state == {}


async def test_a_kind_with_no_revalidator_runs_no_pass(world: _World) -> None:
    world.pages.add(0, written=NOW - timedelta(days=30))
    _registered(world, kind="another-kind")
    turn, _ = await _phase()
    assert world.pages.reads == [] and turn.kind_state == {}


@pytest.mark.parametrize("where", ["revalidator", "page"])
async def test_a_failure_leaves_the_rotation_as_stored_and_the_turn_ok(
    world: _World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    for i in range(4):
        world.pages.add(i, written=NOW - timedelta(days=30))
    stored = asdict(Rotation(after=_uri(0), rotation_started_at=iso(NOW - timedelta(days=1))))
    state = {"detail": json.dumps({revalidation.STATE_KEY: {**stored, "take": 120}})}
    _registered(world, raises=RuntimeError("store down") if where == "revalidator" else None)
    if where == "page":

        async def down(*a: Any, **kw: Any) -> Any:
            raise ConnectionError("store down")

        monkeypatch.setattr(revalidation.store, "revalidation_page", down)
    turn, state = await _phase(state)
    entry = _entry(state)
    assert {k: entry[k] for k in stored} == stored and entry["take"] == 120
    assert entry["last"]["pass"] == "error"
    assert turn.status == "ok" and world.counter.added == {"error": 1}


@pytest.mark.parametrize("stop_after", [None, 1])
async def test_a_key_a_later_build_adds_survives_a_pass(
    world: _World, stop_after: int | None
) -> None:
    for i in range(3):
        world.pages.add(i, written=NOW - timedelta(days=30))
    _registered(world, stop_after=stop_after)
    stored = asdict(Rotation(after=_uri(0), rotation_started_at=iso(NOW - timedelta(days=1))))
    state = {"detail": json.dumps({revalidation.STATE_KEY: {**stored, "take": 120}})}
    _, state = await _phase(state)
    entry = _entry(state)
    assert entry["take"] == 120
    assert entry["last"]["pass"] == ("partial" if stop_after else "complete")


async def test_a_source_removed_during_the_pass_stops_the_turn(world: _World) -> None:
    world.pages.add(0, written=NOW - timedelta(days=30))
    _registered(world, raises=source_sync.SourceGone("acme/handbook/policies"))
    with pytest.raises(source_sync.SourceGone):
        await _phase()


def test_the_setting_allows_no_more_copies_than_a_pass_scans() -> None:
    info = Settings.model_fields["knowledge_revalidate_items_per_pass"]
    assert [m.le for m in info.metadata if hasattr(m, "le")] == [PAGE * SCAN_PAGES]


async def test_a_second_revalidator_for_a_kind_is_refused(world: _World) -> None:
    _registered(world)
    with pytest.raises(ValueError, match=KIND):
        revalidation.register(_Revalidator(world.write))
    assert revalidation.revalidator_for("another-kind") is None


async def test_the_pass_reads_and_hands_only_its_own_sources_copies(world: _World) -> None:
    old = NOW - timedelta(days=30)
    for i in range(3):
        world.pages.add(i, written=old)
    for where in ((ORG, NS, "source:other"), (ORG, "n2", TAG), ("globex", NS, TAG)):
        for i in range(3, 6):
            world.pages.add(i, written=old, where=where)
    rv = _registered(world)
    await _phase()
    assert _handed(rv) == [_uri(i) for i in range(3)]
    assert {where for where, _ in world.pages.reads} == {(ORG, NS, TAG)}


async def test_a_page_of_retired_addresses_moves_the_cursor_and_ends_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(revalidation, "PAGE", 2)
    monkeypatch.setattr(revalidation, "SCAN_PAGES", 1)
    world.pages.retired[(ORG, NS, TAG)] = {_uri(0), _uri(1)}
    rv = _registered(world)
    _, state = await _phase()
    entry = _entry(state)
    assert rv.handed == [] and entry["after"] == _uri(1)
    assert entry["previous_rotation_ended_at"] == ""
    world.at(NOW + timedelta(minutes=15))
    _, state = await _phase(state)
    entry = _entry(state)
    # Only a page with no last address ends the rotation.
    assert entry["after"] == "" and entry["previous_rotation_ended_at"] == iso(world.clock[0])


def _cut_after_one_read(world: _World, monkeypatch: pytest.MonkeyPatch) -> source_sync.Pass:
    """A turn's pass whose document bound is reached once the first page is read."""
    run = _pass()

    async def read_then_cut(*a: Any, **kw: Any) -> tuple[list[dict[str, Any]], str]:
        out = await world.pages.page(*a, **kw)
        run.left = 0
        return out

    monkeypatch.setattr(revalidation.store, "revalidation_page", read_then_cut)
    return run


async def test_a_pass_reads_no_page_once_the_turns_bounds_are_reached(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turn's document bound is reached after the first page read, of two copies
    written within the age: the pass reads no other page, hands nothing and is recorded
    partial, and the next turn reads on past that page."""
    monkeypatch.setattr(revalidation, "PAGE", 2)
    for i in range(6):
        world.pages.add(i, written=NOW - timedelta(days=1 if i < 2 else 30))
    rv = _registered(world)
    _, state = await _phase(run=_cut_after_one_read(world, monkeypatch))
    entry = _entry(state)
    assert len(world.pages.reads) == 1 and rv.handed == []
    assert entry["after"] == _uri(1) and entry["previous_rotation_ended_at"] == ""
    assert entry["last"]["pass"] == "partial" and world.counter.added == {"partial": 1}
    monkeypatch.setattr(revalidation.store, "revalidation_page", world.pages.page)
    world.at(NOW + timedelta(minutes=15))
    await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(2, 6)]


async def test_a_pass_cut_after_a_page_of_due_copies_keeps_its_cursor(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turn's document bound is reached after the first page read, of two due copies:
    the pass reads no other page and hands them, the revalidator stops before the first,
    the cursor stays and the pass is recorded partial, so the next turn hands them first."""
    monkeypatch.setattr(revalidation, "PAGE", 2)
    for i in range(4):
        world.pages.add(i, written=NOW - timedelta(days=30))
    rv = _registered(world)
    _, state = await _phase(run=_cut_after_one_read(world, monkeypatch))
    entry = _entry(state)
    assert len(world.pages.reads) == 1 and _handed(rv) == [_uri(0), _uri(1)]
    assert entry["after"] == "" and entry["last"]["checked"] == 0
    assert entry["last"]["pass"] == "partial" and world.counter.added == {"partial": 1}
    monkeypatch.setattr(revalidation.store, "revalidation_page", world.pages.page)
    world.at(NOW + timedelta(minutes=15))
    await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(4)]


async def test_a_state_without_revalidate_starts_a_rotation(world: _World) -> None:
    """A state written by a build without the pass: its own keys stay, a rotation starts."""
    world.pages.add(0, written=NOW - timedelta(days=30))
    world.pages.add(1, written=NOW - timedelta(days=30))
    rv = _registered(world, stop_after=1)
    before = {"status": "ok", "file_waits": {}, "last_synced_at": iso(NOW)}
    turn, state = await _phase({"detail": json.dumps(before)})
    assert _handed(rv) == [_uri(0), _uri(1)]
    detail = json.loads(state["detail"])
    assert {k: detail[k] for k in before} == before
    entry = detail[revalidation.STATE_KEY]
    assert (entry["rotation_started_at"], entry["after"]) == (iso(NOW), _uri(0))
    assert set(turn.kind_state) == {revalidation.STATE_KEY}


async def test_a_rotation_rests_until_the_age_has_passed_since_it_started(
    world: _World,
) -> None:
    for i in range(3):
        world.pages.add(i, written=NOW - timedelta(days=30))
    rv = _registered(world)
    _, state = await _phase()
    assert len(rv.handed) == 1 and _entry(state)["previous_rotation_started_at"] == iso(NOW)
    world.at(NOW + timedelta(days=6))
    reads = len(world.pages.reads)
    turn, _ = await _phase(state)
    assert len(rv.handed) == 1 and len(world.pages.reads) == reads and turn.kind_state == {}
    world.at(NOW + timedelta(days=7, seconds=600))
    await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(3)]
