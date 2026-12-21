"""`memory.set_aside` over stubbed stores: the refusals in their order, each before any
write (a note's before any read), the rows it may change (a team row and the caller's
own, never another person's), the tags and trace of every version it writes, a repeat
that writes nothing, and the notes a set-aside settles and a restore ends. The write
stub applies `skip` and `update` to the rows the write re-reads, as
`write_versions_by_ids` does."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory.api.models_kinds import MemorySetAsideInput
from server.memory.app import kind_records
from server.memory.app.upstream import RowNotes, RowRef
from server.memory.domain.record_kinds import KindHead, with_set_aside
from server.memory.domain.upstream import Change, Edge, Note, Version
from server.memory.store.lifecycle import CONTENDED_TRIES
from server.memory.store.pg_memory import AdmissionContendedError
from tests.unit._fake_credentials import AWS_KEY_ID
from tests.unit.kinds_rows import head

KEY = "hyp:ledger-latency"
TODAY = datetime(2026, 12, 15, 9, tzinfo=UTC)
STATUS = ("kind-status:refuted", "kind-status-by:exp:ledger-run", "kind-status-on:2026-12-14")


class _World:
    """The rows at the key, what each step read and what the write stored."""

    def __init__(self) -> None:
        self.heads: list[KindHead] = []
        self.traces: dict[str, str] = {}
        self.events: list[str] = []
        self.scope: ReadFilters = WHOLE_NAMESPACE
        self.scopes: list[ReadFilters] = []
        self.blacklisted = False
        self.contended = 0  # writes that answer ADMISSION_CONTENDED before one lands
        self.written: list[dict[str, Any]] = []
        self.notes: dict[RowRef, RowNotes] = {}  # each row's open upstream notes

    def add(self, memory_id: str, *, tags: tuple[str, ...] = STATUS, **over: Any) -> KindHead:
        row = replace(
            head(over.pop("memory_type", "hypothesis"), tags, **over), memory_id=memory_id
        )
        self.heads.append(row)
        self.traces[memory_id] = "conversation:t1"
        return row

    def tags(self, memory_id: str) -> tuple[str, ...]:
        return next(h.tags for h in self.heads if h.memory_id == memory_id)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    import server.memory.app.blacklist_guard as blacklist_guard

    w = _World()

    async def kinds_open() -> bool:
        w.events.append("gate")
        return True

    async def enforce_on_insert(*, org: str, namespace: str, value: str) -> None:
        w.events.append("blacklist")
        if w.blacklisted:
            raise HTTPException(
                status_code=422,
                detail={"code": "BLACKLISTED", "message": "value matches a blacklist pattern"},
            )

    async def kind_heads(org: str, ns: str, keys: list[str], *, scope: ReadFilters, first: Any):
        w.events.append("read")
        w.scopes.append(scope)
        return [
            h
            for h in w.heads
            if h.memory_key in keys and row_in_read_scope(scope, h.user_id, h.session_id)
        ]

    async def key_notes(org: str, ns: str, key: str, *, scope: ReadFilters, op: str):
        w.events.append("notes")
        assert op == "memory.set_aside"
        return {r: n for r, n in w.notes.items() if r.memory_key == key}

    async def write(
        org: str,
        ids: list[str],
        update: Callable[[Any], dict[str, Any]],
        *,
        namespace: str,
        skip: Callable[[Any], bool],
        exact: bool,
        strong: bool,
        carry: tuple[str, ...],
    ) -> int:
        w.events.append("write")
        assert exact and strong and carry == ("tags", "memory_type")
        rows = []
        for h in w.heads:
            if h.memory_id not in ids:
                continue
            row = SimpleNamespace(
                memory_id=h.memory_id,
                memory_type=h.memory_type,
                tags=list(h.tags),
                source_trace=w.traces[h.memory_id],
            )
            if not skip(row):
                rows.append((h, update(row)))
        if w.contended:
            w.contended -= 1
            raise AdmissionContendedError("the memory changed while it was read")
        for h, over in rows:
            w.written.append({"memory_id": h.memory_id, **over})
            w.heads[w.heads.index(h)] = replace(h, tags=tuple(over["tags"]))
            w.traces[h.memory_id] = over["source_trace"]
        return len(rows)

    monkeypatch.setattr(kind_records, "kinds_open", kinds_open)
    monkeypatch.setattr(blacklist_guard, "enforce_on_insert", enforce_on_insert)
    monkeypatch.setattr(kind_records, "kind_heads", kind_heads)
    monkeypatch.setattr(kind_records, "key_notes", key_notes)
    monkeypatch.setattr(kind_records, "write_versions_by_ids", write)
    monkeypatch.setattr(kind_records, "request_scope", lambda: w.scope)
    monkeypatch.setattr(kind_records, "writer_actor", lambda: "human:ana")
    monkeypatch.setattr(kind_records, "utc_now", lambda: TODAY)
    return w


def _set_aside(**kw: Any) -> Any:
    body = {"org": "o", "namespace": "n", "agent": "a", "memory_key": KEY, **kw}
    return asyncio.run(kind_records.handle_memory_set_aside(MemorySetAsideInput(**body)))


def _refusal(**kw: Any) -> tuple[int, str, str]:
    """The status, code (or reason) and message a refused call answers."""
    with pytest.raises((HTTPException, ValidationError, AuthInsufficientError)) as e:
        _set_aside(**kw)
    err = e.value
    if isinstance(err, HTTPException):
        return err.status_code, err.detail["code"], err.detail["message"]
    return err.status_code, err.extra["reason"], err.message


def test_reason_is_required_unless_restore(world: _World) -> None:
    world.add("m-1")
    assert _refusal()[:2] == (422, "field_missing")
    assert world.events == ["gate"]
    assert _set_aside(restore=True).rows[0].changed is False


def test_other_needs_a_note(world: _World) -> None:
    world.add("m-1")
    for note in ("", " \n\t "):
        with pytest.raises(ValidationError) as e:
            _set_aside(reason="other", note=note)
        assert (e.value.extra["reason"], e.value.extra["field"]) == ("field_missing", "note")
    assert "read" not in world.events
    out = _set_aside(reason="other", note="  waiting on\nthe vendor ")
    assert out.kind_state.set_aside is not None
    assert out.kind_state.set_aside.note == "waiting on the vendor"


def test_a_blacklisted_note_is_refused_before_any_write(world: _World) -> None:
    world.add("m-1", tags=())
    world.blacklisted = True
    with pytest.raises(HTTPException) as e:
        _set_aside(reason="constraint", note="project Bluebird budget")
    assert (e.value.status_code, e.value.detail["code"]) == (422, "BLACKLISTED")
    assert world.events == ["gate", "blacklist"] and world.written == []
    # No note, nothing to check.
    world.events.clear()
    _set_aside(reason="constraint")
    assert world.events == ["gate", "read", "notes", "write"]


def test_a_secret_note_is_refused(world: _World) -> None:
    world.add("m-1")
    with pytest.raises(ValidationError) as e:
        _set_aside(reason="other", note=f"the root key is {AWS_KEY_ID}")
    assert (e.value.extra["reason"], e.value.extra["field"]) == ("note_sensitive", "note")
    assert world.events == ["gate", "blacklist"] and world.written == []


def test_each_written_version_carries_the_set_aside_trace(world: _World) -> None:
    world.add("m-1")
    world.traces["m-1"] = "memory.set_aside:conversation:t1\nmoved:{}"
    out = _set_aside(reason="premise", note="fact:ledger-sla")
    (version,) = world.written
    assert version == {
        "memory_id": "m-1",
        "tags": [
            *STATUS,
            "set-aside:premise",
            "set-aside-on:2026-12-15",
            "set-aside-note:fact:ledger-sla",
        ],
        "actor": "human:ana",
        "source_trace": "memory.set_aside:conversation:t1",
    }
    state = out.kind_state
    assert (state.status, state.status_by) == ("refuted", "exp:ledger-run")
    assert state.set_aside is not None and (state.set_aside.reason, state.set_aside.on) == (
        "premise",
        "2026-12-15",
    )
    out = _set_aside(restore=True)
    restored = world.written[-1]
    assert restored["tags"] == list(STATUS)
    assert restored["source_trace"] == "memory.set_aside:conversation:t1"
    assert out.kind_state.set_aside is None and out.kind_state.status == "refuted"


def test_not_a_kind(world: _World) -> None:
    world.add("m-1", memory_type="semantic", tags=())
    assert _refusal(reason="scope") == (
        422,
        "not_a_kind",
        f"{KEY} is a semantic row; only a requirement, hypothesis, experiment or decision "
        "can be set aside",
    )
    assert world.written == []


def test_another_persons_row_is_not_permitted(world: _World) -> None:
    # A namespace-wide token (an admin's too) acting as u-1 reads u-2's row.
    world.add("m-2", user_id="u-2")
    assert _refusal(reason="scope", user_id="u-1") == (
        403,
        "not_permitted",
        f"{KEY} belongs to another person; ask them to set it aside",
    )
    assert world.written == [] and "write" not in world.events
    # The row's own user may.
    assert _set_aside(reason="scope", user_id="u-2").rows[0].changed is True


def test_an_unreadable_row_reads_as_missing(world: _World) -> None:
    world.add("m-2", user_id="u-2")
    world.scope = ReadFilters(scope="own_user", user_id="u-1", session_id=None)
    unreadable = _refusal(reason="scope", user_id="u-1")
    world.heads.clear()
    assert (
        _refusal(reason="scope") == unreadable == (404, "NOT_FOUND", f"no live row under {KEY!r}")
    )
    assert world.scopes == [world.scope, world.scope] and world.written == []


def test_a_narrowed_caller_acts_as_its_own_user(world: _World) -> None:
    world.add("m-1", user_id="u-1")
    world.scope = ReadFilters(scope="own_user", user_id="u-1", session_id=None)
    # The body's user is the transport's to bind; the handler goes by the scope.
    out = _set_aside(reason="priority", user_id="u-9")
    assert [(r.memory_id, r.changed) for r in out.rows] == [("m-1", True)]


def test_a_repeat_writes_nothing(world: _World) -> None:
    world.add("m-1")
    _set_aside(reason="constraint", note="infra budget cut")
    world.written.clear()
    out = _set_aside(reason="constraint", note="infra budget cut")
    assert world.written == [] and [r.changed for r in out.rows] == [False]
    # A new reason rewrites the family; a restore of a row not set aside writes nothing.
    _set_aside(reason="scope")
    assert world.tags("m-1") == (*STATUS, "set-aside:scope", "set-aside-on:2026-12-15")
    _set_aside(restore=True)
    world.written.clear()
    assert [r.changed for r in _set_aside(restore=True).rows] == [False]
    assert world.written == []


def _note(memory_id: str, agent: str, user_id: str = "-") -> tuple[RowRef, RowNotes]:
    """A row at the key with an open `revised` note on its edge to `fact:sla`."""
    e = Edge(KEY, "fact:sla", "depends_on", datetime(2026, 12, 1, tzinfo=UTC))
    up = Version("fact:sla", "m-up", "a", "-", "-", 2, datetime(2026, 12, 10, tzinfo=UTC))
    born = datetime(2026, 11, 1, tzinfo=UTC)
    dependent = Version(KEY, memory_id, agent, user_id, "-", 1, born)
    change = Change(e, up, "revised", up.stamped_at, "human:eli", None)
    note = Note(dependent, e, e.written_at, (change,))
    return RowRef("n", agent, user_id, "-", KEY), RowNotes("changed", (note,))


def test_setting_aside_answers_the_notes_it_settles(world: _World) -> None:
    """Fails when the answer leaves out a note the set-aside settled, or lists one on a row
    whose state it did not change (a refuted row stays refuted, another person's row is not
    written), or any on a restore."""
    world.add("m-req", memory_type="requirement", tags=())
    world.add("m-hyp", agent="b")
    world.add("m-other", memory_type="requirement", tags=(), user_id="u-2")
    world.notes = dict([_note("m-req", "a"), _note("m-hyp", "b"), _note("m-other", "a", "u-2")])
    out = _set_aside(reason="premise", note="fact:sla")
    assert [r.changed for r in out.rows] == [True, True]
    [settled] = out.notes_settled
    assert (settled.upstream_key, settled.change) == ("fact:sla", "revised")
    assert [r.memory_id for r in settled.rows] == ["m-req"]
    # The same reason and note again write nothing and settle nothing; with no row left to
    # start a state run (set aside, or refuted), the notes are not read.
    world.events.clear()
    assert _set_aside(reason="premise", note="fact:sla").notes_settled == []
    assert _set_aside(reason="scope").notes_settled == []
    assert _set_aside(restore=True).notes_settled == []
    assert "notes" not in world.events


def test_a_restore_answers_only_the_reinstated_notes_it_ends(world: _World) -> None:
    """Fails when a restore answers a note other than a `reinstated` one, or one on a row it
    did not restore, or reads the notes when no row was set aside for its premise."""
    premise = tuple(with_set_aside((), "premise", "fact:sla", TODAY.date()))
    world.add("m-req", memory_type="requirement", tags=premise)
    world.add("m-other", memory_type="requirement", tags=premise, user_id="u-2")
    world.notes = {}
    for memory_id, user_id in (("m-req", "-"), ("m-other", "u-2")):
        ref, notes = _note(memory_id, "a", user_id)
        [note] = notes.notes
        # The premise returned before the newer revision, which the restore leaves open.
        back = Change(note.edge, note.changes[0].row, "reinstated", TODAY, "human:eli", None)
        newer = replace(note.changes[0], changed_at=datetime(2026, 12, 16, tzinfo=UTC))
        world.notes[ref] = RowNotes("changed", (replace(note, changes=(back, newer)),))
    out = _set_aside(restore=True)
    assert [r.changed for r in out.rows] == [True]
    [settled] = out.notes_settled
    assert (settled.upstream_key, settled.change) == ("fact:sla", "reinstated")
    assert [r.memory_id for r in settled.rows] == ["m-req"]
    # A row set aside for another reason hears no premise return: its restore reads nothing.
    _set_aside(reason="scope")
    world.events.clear()
    assert _set_aside(restore=True).notes_settled == []
    assert "notes" not in world.events


def test_team_and_own_rows_are_both_written(world: _World) -> None:
    world.add("m-team", agent="b")
    world.add("m-own", user_id="u-1")
    world.add("m-other", user_id="u-2")
    world.add("m-fact", memory_type="semantic", tags=(), user_id="u-1", agent="c")
    out = _set_aside(reason="priority", user_id="u-1")
    assert [(r.memory_id, r.user_id, r.changed) for r in out.rows] == [
        ("m-team", "-", True),
        ("m-own", "u-1", True),
    ]
    assert {v["memory_id"] for v in world.written} == {"m-team", "m-own"}
    assert world.tags("m-other") == STATUS and world.tags("m-fact") == ()
    # The answer's state is the caller's own row's.
    world.heads[1] = replace(world.heads[1], tags=("set-aside:scope",))
    out = _set_aside(restore=True, user_id="u-1")
    assert [r.changed for r in out.rows] == [True, True]
    assert out.kind_state.status == "open"


def test_a_contended_write_is_tried_again_then_answers_503(world: _World) -> None:
    world.add("m-1")
    world.contended = CONTENDED_TRIES - 1
    assert [r.changed for r in _set_aside(reason="priority").rows] == [True]
    assert world.events.count("write") == CONTENDED_TRIES and len(world.written) == 1
    world.contended = CONTENDED_TRIES
    with pytest.raises(AdmissionContendedError):
        _set_aside(reason="scope")
    assert world.tags("m-1")[-2:] == ("set-aside:priority", "set-aside-on:2026-12-15")


def test_the_gate_refuses_before_anything_else(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(kind_records, "kinds_open", closed)
    world.add("m-1")
    with pytest.raises(OverloadedError) as e:
        _set_aside()
    assert (e.value.status_code, e.value.extra["retry_after_s"]) == (503, 30)
    assert world.events == []


def test_each_refusal_answers_its_copy_row(world: _World) -> None:
    """Every refusal the handler raises, with its status, code and words."""
    world.add("m-2", user_id="u-2")
    world.add("fact", memory_type="semantic", tags=(), memory_key="fact:ledger-sla")
    rows = {
        "reason": _refusal(),
        "note": _refusal(reason="other"),
        "sensitive": _refusal(reason="other", note="password: hunter2hunter2"),
        "missing": _refusal(reason="scope", memory_key="hyp:nowhere"),
        "kind": _refusal(reason="scope", memory_key="fact:ledger-sla"),
        "permitted": _refusal(reason="scope", user_id="u-1"),
    }
    assert rows == {
        "reason": (422, "field_missing", "reason is required unless restore is true"),
        "note": (422, "field_missing", "note is required when reason is other"),
        "sensitive": (
            422,
            "note_sensitive",
            "the note reads as a secret or other high-sensitivity text; set it aside without "
            "it or reword it",
        ),
        "missing": (404, "NOT_FOUND", "no live row under 'hyp:nowhere'"),
        "kind": (
            422,
            "not_a_kind",
            "fact:ledger-sla is a semantic row; only a requirement, hypothesis, experiment or "
            "decision can be set aside",
        ),
        "permitted": (
            403,
            "not_permitted",
            f"{KEY} belongs to another person; ask them to set it aside",
        ),
    }
