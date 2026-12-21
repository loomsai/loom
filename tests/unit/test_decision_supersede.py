"""decision.record `supersedes` over stubbed stores: which named decisions retire behind
the new one, how each other key is answered, the refusals before and after the write,
and the same call sent again after a failure. The record's close and the read of rows
already behind the new one are in test_decision_retirement.py (clickhouse-local)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import (
    AuthInsufficientError,
    BackendTimeoutError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import decision_supersede as ds
from server.memory.app import decisions as svc
from server.memory.app.standing import behind as standing_behind
from tests.unit.decision_inputs import record_input

_NEW = svc.decision_key("deploy", "Roll back or hotfix the 26.5 image?")
_D = svc.decision_key("deploy", "Ship the hotfix on Fridays?")
_E = svc.decision_key("deploy", "Pin the base image?")
_F = svc.decision_key("deploy", "Canary every release?")
_NEW_ID = "new-row"
_NEW_ROW = {"memory_id": _NEW_ID, "source_class": "asserted"}  # the decision as stored


def _row(mid: str, key: str, *, user: str = "-", session: str = "-", **kw: Any) -> dict:
    return {
        "memory_id": mid,
        "namespace": "n",
        "agent": "claude",
        "user_id": user,
        "session_id": session,
        "memory_key": key,
        "memory_type": "decision",
        "value": f"text of {mid}",
        "status": "active",
        "pinned": 0,
        "tags": [],
        **kw,
    }


class _World:
    """The stores supersede_keys reads and writes: the rows (each as written), which of
    them are locked or retyped since the read, the standing of the successor each would
    retire behind, what was retired, recorded and closed, which retirements the re-read
    could not confirm (`unconfirmed`), and how the retirement fails (`fail`, raised
    before the write or, with `fail_after_write`, after it)."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.locked: set[str] = set()
        self.retyped: dict[str, str] = {}
        self.behind: dict[str, float] = {}
        self.retired: list[str] = []
        self.planned: list[dict] = []
        self.settled: list[dict] = []
        self.kept: list[dict] = []
        self.closed: list[tuple[list[str], str]] = []
        self.unconfirmed: set[str] = set()
        self.fail: BaseException | None = None
        self.fail_after_write = False
        self.scope_refused = False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    from server.memory import store
    from server.memory.app import key_supersession
    from server.memory.app import standing as row_standing

    w = _World([])

    def scope() -> Any:
        if w.scope_refused:
            raise AuthInsufficientError("the token's scope does not resolve")
        return WHOLE_NAMESPACE

    async def live_rows(org, namespace, keys, *, ch, scope, superseded_by=""):
        def read(r: dict) -> bool:
            if r["status"] == "superseded":
                return bool(superseded_by) and r.get("superseded_by") == superseded_by
            return True

        return [dict(r) for r in w.rows if r["memory_key"] in keys and read(r)]

    async def behind(org, namespace, victims, *, ch=None, known=()):
        assert all(v["superseded_by"] == _NEW_ID for v in victims)
        assert list(known) == [_NEW_ROW], "the new decision ranks as stored, unread"
        return {v["memory_id"]: w.behind.get(v["memory_id"], 0.5) for v in victims}

    async def owe(*, org, namespace, victims, reason, agent=""):
        assert reason == "decision_supersedes"
        w.planned = list(victims)
        return "intent"

    async def supersede(org, victims, *, namespace, ch=None, skip=None, strong=False, **kw):
        assert strong, "the retirement reads read-your-writes"
        if w.fail is not None and not w.fail_after_write:
            raise w.fail
        stored = {r["memory_id"]: r for r in w.rows}
        heads = [
            SimpleNamespace(
                memory_id=mid,
                memory_type=w.retyped.get(mid, stored[mid]["memory_type"]),
                status=stored[mid]["status"],
                pinned=bool(stored[mid]["pinned"]),
                lock_mode="read_only" if mid in w.locked else "",
                source_class=stored[mid].get("source_class", "asserted"),
                version=1,
            )
            for mid in (v["memory_id"] for v in victims)
        ]
        written = [h for h in heads if not skip(h)]
        for h in written:
            stored[h.memory_id].update(status="superseded", superseded_by=_NEW_ID)
        w.retired += [h.memory_id for h in written]
        rows = [{"memory_id": h.memory_id, "version": 2} for h in written]
        kw["on_written"]([r for r in rows if r["memory_id"] not in w.unconfirmed])
        if unconfirmed := [r for r in rows if r["memory_id"] in w.unconfirmed]:
            await kw["on_unconfirmed"](unconfirmed)
        if w.fail is not None:
            raise w.fail  # the embeddings mirror, after loom.memory took the write
        return len(written)

    async def settle(*, org, namespace, retired, reason, follows, agent="", intent=None):
        assert reason == "decision_supersedes" and intent == "intent"
        w.settled = list(retired)

    async def refuse(*, org, namespace, kept, path):
        w.kept = list(kept)

    async def close(org, namespace, keys, *, schema, version, status="tombstoned", ch=None):
        assert schema == "decision"
        w.closed.append((list(keys), status))

    monkeypatch.setattr(ds, "request_scope", scope)
    monkeypatch.setattr(ds, "get_client", lambda: object())
    monkeypatch.setattr(key_supersession, "live_rows", live_rows)
    monkeypatch.setattr(row_standing, "behind", behind)
    monkeypatch.setattr(ds, "owe_retirements", owe)
    monkeypatch.setattr(store, "supersede_duplicates", supersede)
    monkeypatch.setattr(ds, "settle_retirements", settle)
    monkeypatch.setattr(ds, "refuse_outranked", refuse)
    monkeypatch.setattr(ds, "tombstone_kind_records", close)
    return w


def _asked(*keys: str, user_id: str = "u1", session_id: str = "s1") -> ds.Supersession:
    """The keys a call names, as the new decision's writer."""
    return ds.Supersession(
        org="o",
        namespace="n",
        agent="claude",
        user_id=user_id,
        session_id=session_id,
        supersedes=list(keys),
    )


async def _supersede(*keys: str, user_id: str = "u1", session_id: str = "s1") -> ds.SupersedeResult:
    asked = _asked(*keys, user_id=user_id, session_id=session_id)
    return await ds.supersede_keys(asked, new_key=_NEW, new_row=_NEW_ROW, follows=[])


def _skipped(result: ds.SupersedeResult) -> dict[str, tuple[str, str]]:
    return {s.key: (s.reason, s.message) for s in result.skipped}


async def test_team_and_own_rows_retire_others_are_not_permitted(world: _World) -> None:
    world.rows = [
        _row("team-d", _D),
        _row("own-d", _D, user="u1"),
        _row("own-d-no-session", _D, user="u1", session=""),
        _row("team-e", _E),
        _row("other-e", _E, user="u2"),
        _row("own-other-session-f", _F, user="u1", session="s2"),
    ]
    result = await _supersede(_D, _E, _F)
    assert sorted(world.retired) == ["own-d", "own-d-no-session", "team-d", "team-e"]
    assert all(v["superseded_by_key"] == _NEW for v in world.settled)
    # The key still holds another person's row (or the caller's from another session):
    # it is not superseded, so its record stays open.
    assert result.superseded_keys == [_D]
    assert _skipped(result) == {
        _E: ("not_permitted", ds._OTHERS),
        _F: ("not_permitted", ds._OTHERS),
    }
    assert world.closed == [([_D], "superseded")]


async def test_unknown_for_unreadable_absent_and_malformed_keys(world: _World) -> None:
    # The read scope keeps another person's private row out of `live_rows` altogether:
    # the key reads as one that holds nothing.
    result = await _supersede(_D, "not-a-key", "decision:0123")
    unknown = ("unknown", "no live decision you can read at this key in n")
    assert _skipped(result) == dict.fromkeys([_D, "not-a-key", "decision:0123"], unknown)
    assert result.superseded_keys == [] and world.retired == [] and world.closed == []


async def test_a_scope_that_does_not_resolve_answers_every_key_unknown(world: _World) -> None:
    world.rows = [_row("team-d", _D)]
    world.scope_refused = True
    result = await _supersede(_D)
    assert [s.reason for s in result.skipped] == ["unknown"] and world.retired == []


async def test_a_memory_row_of_another_type_at_the_key_is_no_decision(world: _World) -> None:
    world.rows = [_row("note", _D, memory_type="semantic")]
    result = await _supersede(_D)
    assert [s.reason for s in result.skipped] == ["unknown"] and world.retired == []


async def test_same_key_and_dedupe(world: _World) -> None:
    world.rows = [_row("team-d", _D), _row("new-row", _NEW)]
    result = await _supersede(_NEW, _D, f" {_D} ")
    assert result.superseded_keys == [_D]
    assert _skipped(result) == {_NEW: ("same_key", ds._SAME)}
    assert world.retired == ["team-d"]


async def test_pinned_row_is_not_permitted_with_the_unpin_message(world: _World) -> None:
    world.rows = [
        _row("pinned-d", _D, pinned=1),
        _row("team-d", _D),
        _row("locked-e", _E),
        _row("trusted-f", _F, source_class="asserted"),
    ]
    world.locked = {"locked-e"}
    world.behind = {"trusted-f": -1.0}  # the new decision stands below the row it names
    result = await _supersede(_D, _E, _F)
    # A pinned row is never planned; a locked one is refused at the write, an outranked
    # one goes to review beside the new decision.
    assert {v["memory_id"] for v in world.planned} == {"team-d", "locked-e", "trusted-f"}
    assert world.retired == ["team-d"]
    assert [k["memory_id"] for k in world.kept] == ["trusted-f"]
    assert _skipped(result) == {
        _D: ("not_permitted", ds._PINNED_OR_LOCKED),
        _E: ("not_permitted", ds._PINNED_OR_LOCKED),
        _F: ("not_permitted", ds._OUTRANKED),
    }
    assert "memory.unpin" in ds._PINNED_OR_LOCKED and "memory.unlock" in ds._PINNED_OR_LOCKED
    assert result.superseded_keys == [] and world.closed == []


@pytest.mark.parametrize(
    ("source_class", "retired", "kept"),
    [("asserted", ["team-d"], []), ("external", [], ["team-d"])],
)
async def test_the_new_decision_ranks_as_stored_with_no_read_of_it(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    source_class: str,
    retired: list[str],
    kept: list[str],
) -> None:
    # Ranked from a read back that failed, the new decision would stand lowest and every
    # row it names would stay live above it. Its class as stored decides instead.
    from server.memory import store
    from server.memory.app import standing as row_standing

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise TimeoutError("no replica answered")

    monkeypatch.setattr(row_standing, "behind", standing_behind)
    monkeypatch.setattr(store, "get_by_id", unread)
    world.rows = [_row("team-d", _D, source_class="asserted")]
    new_row = {**_NEW_ROW, "source_class": source_class}
    result = await ds.supersede_keys(_asked(_D), new_key=_NEW, new_row=new_row, follows=[])
    assert world.retired == retired and [k["memory_id"] for k in world.kept] == kept
    if retired:
        assert result.superseded_keys == [_D] and result.skipped == []
    else:  # an external decision stands below the asserted one it names
        assert _skipped(result) == {_D: ("not_permitted", ds._OUTRANKED)}


async def test_a_retirement_a_person_chose_reads_no_standing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A person read both decisions and chose the retirement (an accepted suggestion): a row
    # above the new decision retires and nothing goes to review; a pin and a lock still hold.
    from server.memory.app import standing as row_standing

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no row outranks a person's choice, so none is ranked")

    monkeypatch.setattr(row_standing, "behind", unread)
    world.rows = [
        _row("trusted-d", _D, source_class="asserted"),
        _row("pinned-e", _E, pinned=1),
        _row("locked-f", _F),
    ]
    world.locked = {"locked-f"}
    extracted = {**_NEW_ROW, "source_class": "extracted"}
    result = await ds.supersede_keys(
        _asked(_D, _E, _F),
        new_key=_NEW,
        new_row=extracted,
        follows=[],
        chosen={"trusted-d", "pinned-e", "locked-f"},
    )
    assert world.retired == ["trusted-d"] and world.kept == []
    assert result.superseded_keys == [_D] and world.closed == [([_D], "superseded")]
    assert _skipped(result) == dict.fromkeys([_E, _F], ("not_permitted", ds._PINNED_OR_LOCKED))


@pytest.mark.parametrize("chosen", ["team-d", "other-d"])
async def test_a_chosen_retirement_leaves_a_key_with_another_live_decision_whole(
    world: _World, chosen: str
) -> None:
    # A team decision replaces the one a person was shown at _D, where another person's
    # decision stands too. Fails when the team row retires anyway (whichever was shown)
    # while the key answers not_permitted, its record open and no edge written.
    world.rows = [_row("team-d", _D), _row("other-d", _D, user="u2")]
    result = await ds.supersede_keys(
        _asked(_D, user_id="-", session_id="-"),
        new_key=_NEW,
        new_row=_NEW_ROW,
        follows=[],
        chosen={chosen},
    )
    assert world.retired == [] and world.closed == []
    assert _skipped(result) == {_D: ("not_permitted", ds._OTHERS)}


async def test_a_chosen_retirement_retires_only_the_rows_shown(world: _World) -> None:
    # The caller's own row at _E was not shown beside the team row chosen there: neither
    # retires. _F holds only the row chosen, which retires and closes its record.
    world.rows = [
        _row("team-e", _E),
        _row("own-e", _E, user="u1"),
        _row("team-f", _F),
    ]
    result = await ds.supersede_keys(
        _asked(_E, _F), new_key=_NEW, new_row=_NEW_ROW, follows=[], chosen={"team-e", "team-f"}
    )
    assert world.retired == ["team-f"] and world.closed == [([_F], "superseded")]
    assert result.superseded_keys == [_F]
    assert _skipped(result) == {_E: ("not_permitted", ds._UNCHOSEN)}


async def test_a_chosen_decision_under_a_plain_key_never_retires(world: _World) -> None:
    # A memory adopted as a decision through a kind suggestion keeps its own key. A person
    # who chose it is answered as `decision.record` naming it is: nothing retires and no
    # record closes, which is why the suggestion pass never suggests it replaced.
    world.rows = [_row("adopted", "export/nightly-dump")]
    result = await ds.supersede_keys(
        _asked("export/nightly-dump"),
        new_key=_NEW,
        new_row=_NEW_ROW,
        follows=[],
        chosen={"adopted"},
    )
    unknown = ("unknown", "no live decision you can read at this key in n")
    assert _skipped(result) == {"export/nightly-dump": unknown}
    assert result.superseded_keys == [] and world.retired == [] and world.closed == []


async def test_shared_keys_name_the_keys_a_chosen_retirement_leaves_whole(
    world: _World,
) -> None:
    # The keys the suggestion pass leaves out: one holding another live decision beside
    # the one shown, whoever's it is. A row of another type or one already superseded
    # shares nothing, and a key not shaped as a decision key is not read.
    world.rows = [
        _row("team-d", _D),
        _row("other-d", _D, user="u2"),
        _row("team-e", _E),
        _row("note-e", _E, memory_type="semantic"),
        _row("team-f", _F),
        _row("old-f", _F, status="superseded", superseded_by="x"),
    ]
    shown = {_D: "team-d", _E: "team-e", _F: "team-f", "not-a-key": "note"}
    assert await ds.shared_keys("o", "n", shown, scope=WHOLE_NAMESPACE) == {_D}


async def test_a_decision_stored_as_a_proposal_supersedes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under the namespace's review rule memory.set stores the decision as a proposal, which
    # no read serves until a person accepts it: the decisions it names stay served.
    from server.memory.app import decision as h

    monkeypatch.setattr(h, "follow_beside_response", lambda **kw: None)
    world.rows = [_row("team-d", _D), _row("team-e", _E)]
    proposal = {**_NEW_ROW, "status": "proposed"}
    written = h.WrittenDecision(record_id="rec-1", row=proposal)
    inp = record_input(supersedes=[_D, _E, _D, _NEW, "not-a-key"])
    result = await h._supersede(inp, _NEW, written, [])
    assert result.superseded_keys == []
    # The call's own key and text that is no key answer as without the review rule.
    assert _skipped(result) == {
        **dict.fromkeys([_D, _E], ("not_permitted", ds._AWAITS_REVIEW)),
        _NEW: ("same_key", ds._SAME),
        "not-a-key": ("unknown", "no live decision you can read at this key in n"),
    }
    assert world.planned == [] and world.retired == [] and world.closed == []


async def test_proposed_with_supersedes_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import decision as h

    async def no_write(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a refused call writes nothing")

    monkeypatch.setattr(h, "_record", no_write)
    monkeypatch.setattr(h, "active_record", no_write)
    with pytest.raises(ValidationError) as refused:
        await h.handle_decision_record(record_input(stage="proposed", supersedes=[_D]))
    assert refused.value.extra["reason"] == "supersedes_proposed"
    assert "stage decided" in refused.value.message


@pytest.mark.parametrize(
    ("failure", "status", "code", "detail"),
    [
        (
            TimeoutError("ClickHouse did not answer"),
            503,
            "BACKEND_UNAVAILABLE",
            {"retry_after_s": 1},
        ),
        (
            BackendTimeoutError("the write ran past 60 s", statement_class="write", timeout_s=60),
            504,
            "BACKEND_TIMEOUT",
            {"statement_class": "write", "timeout_s": 60},
        ),
        (
            OverloadedError("the pool is busy", retry_after_s=30),
            503,
            "OVERLOADED",
            {"retry_after_s": 30},
        ),
        (NotFoundError("no such schema"), 500, "INTERNAL_ERROR", {}),
        (KeyError("memory_id"), 500, "INTERNAL_ERROR", {}),
    ],
)
async def test_supersede_failure_names_the_recorded_key(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    status: int,
    code: str,
    detail: dict[str, Any],
) -> None:
    # 503 only when the store did not answer: a defect answers 500, never a 4xx. A server
    # error keeps its code and detail, its retry hint included, under this op's name.
    from server.memory.app import decision as h

    followed: list[Any] = []
    monkeypatch.setattr(h, "follow_beside_response", lambda **kw: followed.append(kw))
    world.rows = [_row("team-d", _D)]
    world.fail = failure
    written = h.WrittenDecision(record_id="rec-1", row=_NEW_ROW)
    # Named twice, beside the call's own key and text that is no key.
    inp = record_input(supersedes=[_D, f" {_D} ", _NEW, "not-a-key"])
    with pytest.raises(LoomServerError) as failed:
        await h._supersede(inp, _NEW, written, [])
    assert (failed.value.status_code, failed.value.code) == (status, code)
    # The call revised no claims of its own: no resting document to name.
    unrevised = {"resting_documents": [], "resting_documents_total": 0}
    assert (
        failed.value.extra.items()
        >= {**detail, "operation": "decision.record", **unrevised}.items()
    )
    hint = detail.get("retry_after_s")
    assert failed.value.headers() == (None if hint is None else {"Retry-After": str(hint)})
    # The keys it worked on, each once.
    assert failed.value.message == (
        f"decision {_NEW} is recorded; superseding {_D} failed: call decision.record again "
        "with the same fields"
    )
    # What did retire before the failure is still followed.
    assert [kw["op"] for kw in followed] == ["decision.record"]
    assert world.closed == []


async def test_the_same_call_again_supersedes_what_a_failed_call_retired(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The rows retired, then the call failed before the records closed. The same call
    # again finds them behind its decision's row: it retires nothing more, answers the key
    # as the first call would have, and closes its record.
    from server.memory.app import decision as h

    monkeypatch.setattr(h, "follow_beside_response", lambda **kw: None)
    world.rows = [
        _row("team-d", _D),
        _row("team-e", _E),
        _row("other-e", _E, user="u2"),
        _row("old-f", _F, status="superseded", superseded_by="another-row"),
    ]
    world.fail, world.fail_after_write = TimeoutError("the mirror did not answer"), True
    inp = record_input(supersedes=[_D, _E, _F], user_id="u1", session_id="s1")
    written = h.WrittenDecision(record_id="rec-1", row=_NEW_ROW)
    with pytest.raises(LoomServerError) as failed:
        await h._supersede(inp, _NEW, written, [])
    assert failed.value.code == "BACKEND_UNAVAILABLE"
    assert sorted(world.retired) == ["team-d", "team-e"] and world.closed == []
    world.fail = None
    result = await h._supersede(inp, _NEW, written, [])
    assert result.superseded_keys == [_D] and world.closed == [([_D], "superseded")]
    assert {s.key: s.reason for s in result.skipped} == {_E: "not_permitted", _F: "unknown"}
    assert sorted(world.retired) == ["team-d", "team-e"]


async def test_a_retirement_no_read_confirmed_fails_the_call_until_it_is_sent_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The re-read still showed team-d's older version: its retirement is recorded as
    # unconfirmed and counts for no key, so the call answers 503 before any record closes.
    # The same call again finds the row behind its decision's row.
    from server.memory.app import decision as h

    monkeypatch.setattr(h, "follow_beside_response", lambda **kw: None)
    world.rows = [_row("team-d", _D), _row("team-e", _E)]
    world.unconfirmed = {"team-d"}
    inp = record_input(supersedes=[_D, _E], user_id="u1", session_id="s1")
    written = h.WrittenDecision(record_id="rec-1", row=_NEW_ROW)
    with pytest.raises(LoomServerError) as failed:
        await h._supersede(inp, _NEW, written, [])
    assert (failed.value.status_code, failed.value.code) == (503, "BACKEND_UNAVAILABLE")
    assert f"decision {_NEW} is recorded" in failed.value.message
    assert {v["memory_id"]: v.get("unconfirmed") for v in world.settled} == {
        "team-d": True,
        "team-e": None,
    }
    assert world.closed == []
    world.unconfirmed = set()
    result = await h._supersede(inp, _NEW, written, [])
    assert result == ds.SupersedeResult([_D, _E], [])
    assert world.closed == [([_D, _E], "superseded")]
    assert sorted(world.retired) == ["team-d", "team-e"]


async def test_a_row_retyped_since_the_read_is_left_and_its_key_unknown(world: _World) -> None:
    # A row retyped to a requirement is judged alone: no retirement across keys takes it,
    # and the key no longer holds a decision.
    world.rows = [_row("team-d", _D)]
    world.retyped = {"team-d": "requirement"}
    result = await _supersede(_D)
    assert world.retired == [] and result.superseded_keys == []
    assert [s.reason for s in result.skipped] == ["unknown"]


async def test_under_postgres_a_superseded_keys_records_close_through_their_heads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a decision's record is a head: the supersede closes the heads in
    Postgres (`record_publish.retire`), whose job carries the closed versions to
    ClickHouse, and sends ClickHouse no closing statement of its own."""
    from server.core import pg
    from server.memory.app import record_publish

    retired: list[tuple[Any, ...]] = []

    async def retire(org: str, namespace: str, keys: list[str], *, kind: str, status: str) -> None:
        retired.append((org, namespace, list(keys), kind, status))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(record_publish, "retire", retire)
    world.rows = [_row("team-d", _D), _row("other-e", _E, user="u2")]
    result = await _supersede(_D, _E)
    assert result.superseded_keys == [_D]
    assert retired == [("o", "n", [_D], "decision", "superseded")]
    assert world.closed == []
