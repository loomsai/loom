# ruff: noqa: F811 — the `mem` fixture is imported from test_session_brief and named in signatures
"""`session.brief_save` beside another save of the same brief: the head read again under
the brief's claim, the rebase onto a head that moved during the model call, and the 503
answers before and after the insert was sent. Over the in-memory brief store; no lease
store, except the case that runs the real claim on the Keeper fake."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import leases
from server.core.ch_writes import mirrored_insert_settings
from server.core.errors import BackendTimeoutError, BackendUnavailableError, OverloadedError
from server.memory.api.models_session_brief import (
    SessionBriefDeleteInput,
    SessionBriefGetInput,
    SessionBriefSaveInput,
    SessionBriefSaveOutput,
)
from server.memory.app import session_brief as h
from server.memory.domain import session_brief as sb
from server.memory.domain import session_brief_render as sb_render
from server.memory.domain.session_brief import BriefEvent as E
from tests.unit.test_claim_write_settlement import Keeper
from tests.unit.test_session_brief import IDENT, _MemCH, mem  # noqa: F401 — fixture reuse

KEY = "work/ledger-move"


def _body(**kw: Any) -> SessionBriefSaveInput:
    return SessionBriefSaveInput(**{**IDENT, "brief_key": KEY, "trigger": "model", **kw})


def _save(**kw: Any) -> SessionBriefSaveOutput:
    return asyncio.run(h.handle_session_brief_save(_body(**kw)))


def _sections(tag: str) -> sb.BriefSections:
    return sb.BriefSections(
        decisions=[sb.BriefDecision(what=f"{tag} decision")],
        dead_ends=[sb.BriefDeadEnd(tried=f"{tag} dead end")],
        done=[sb.BriefDone(what=f"{tag} done")],
    )


def _another_save(**kw: Any) -> Callable[[], Awaitable[Any]]:
    return lambda: h.handle_session_brief_save(_body(**kw))


def _claim(
    monkeypatch: pytest.MonkeyPatch,
    *,
    meanwhile: Callable[[], Awaitable[Any]] | None = None,
    held: bool = True,
    block_s: float | None = None,
) -> None:
    """The brief's claim: `meanwhile` runs once, before the first save takes it (another
    save landing during that save's model call), and a block that runs past `block_s` is
    cut off with ClaimExpired, as `leases.holding` cuts it."""
    pending = [meanwhile] if meanwhile else []

    @asynccontextmanager
    async def claim(org: str, namespace: str, stored_key: str) -> AsyncIterator[bool]:
        if pending:
            await pending.pop()()
        if not held:
            yield False
            return
        try:
            async with asyncio.timeout(block_s):
                yield True
        except TimeoutError as e:
            raise leases.ClaimExpired("the work under the claim ran out", operation="c") from e

    monkeypatch.setattr(h, "_save_claim", claim)


def _head_reads(mem: _MemCH, monkeypatch: pytest.MonkeyPatch, *, slow_from: int = 0) -> list[int]:
    """Counts the point reads of the brief; from the `slow_from`-th on (1-based), each
    takes a second."""
    reads = [0]
    query_one = mem.query_one

    async def counted(sql: str, params: dict[str, Any] | None = None) -> Any:
        if "FROM loom.session_briefs FINAL" in sql:
            reads[0] += 1
            if slow_from and reads[0] >= slow_from:
                await asyncio.sleep(1)
        return await query_one(sql, params)

    monkeypatch.setattr(mem, "query_one", counted)
    return reads


def _stored(mem: _MemCH) -> sb.BriefSections:
    return sb_render.sections_from_json(mem._newest()[KEY]["sections"])


def test_a_save_rebases_onto_a_head_another_save_wrote_during_its_model_call(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim(monkeypatch)
    _save(sections=_sections("base").model_copy(update={"goal": "move the ledger"}))
    sent: list[Any] = []
    insert = mem.insert

    async def recorded(table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        sent.append(settings)
        await insert(table, rows, settings)

    monkeypatch.setattr(mem, "insert", recorded)
    _claim(monkeypatch, meanwhile=_another_save(session_id="s2", sections=_sections("theirs")))
    out = _save(sections=_sections("ours"))
    assert out.changed and out.revision == 3
    stored = _stored(mem)
    assert [d.what for d in stored.decisions] == [
        "base decision",
        "theirs decision",
        "ours decision",
    ]
    assert [d.tried for d in stored.dead_ends] == [
        "base dead end",
        "theirs dead end",
        "ours dead end",
    ]
    assert [d.what for d in stored.done] == ["base done", "theirs done", "ours done"]
    assert stored.goal == "move the ledger"
    # The sessions come from the head, which the other session's save wrote.
    assert mem._newest()[KEY]["source_sessions"] == ["s1", "s2"]
    assert sent == [mirrored_insert_settings(), mirrored_insert_settings()]


def test_a_state_section_the_other_save_changed_survives_a_save_that_left_it_alone(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim(monkeypatch)
    _save(sections=sb.BriefSections(status="A", next_steps=["step A"]))
    changed = sb.BriefSections(status="B", next_steps=["step B"])
    _claim(monkeypatch, meanwhile=_another_save(session_id="s2", sections=changed))
    # Ours carries the base's status and next steps, which it did not change.
    _save(sections=_sections("ours"))
    stored = _stored(mem)
    assert (stored.status, stored.next_steps) == ("B", ["step B"])
    assert [d.what for d in stored.decisions] == ["ours decision"]


def test_a_rebased_save_keeps_out_the_files_its_written_list_left_out(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    def files(*paths: str) -> list[sb.BriefFile]:
        return [sb.BriefFile(path=p) for p in paths]

    _claim(monkeypatch)
    _save(sections=sb.BriefSections(files=files("a.py", "b.py")))
    # The other save leaves the files alone, so the head still lists a.py and b.py.
    _claim(monkeypatch, meanwhile=_another_save(session_id="s2", sections=_sections("theirs")))
    _save(sections=sb.BriefSections(files=files("x.py")))
    assert [f.path for f in _stored(mem).files] == ["x.py"]


def test_if_revision_is_checked_against_the_head_under_the_claim(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim(monkeypatch)
    _save(sections=_sections("base"))
    _claim(monkeypatch, meanwhile=_another_save(session_id="s2", sections=_sections("theirs")))
    with pytest.raises(HTTPException) as e:
        _save(sections=_sections("ours"), if_revision=1)
    assert e.value.status_code == 409
    assert e.value.detail["code"] == "BRIEF_REVISION_MISMATCH"
    assert e.value.detail["revision"] == 2
    assert [r["revision"] for r in mem.rows] == [1, 2]


def test_no_claim_answers_503_overloaded_with_retry_2(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim(monkeypatch)
    _save(sections=_sections("base"))
    reads = _head_reads(mem, monkeypatch)
    _claim(monkeypatch, held=False)
    with pytest.raises(OverloadedError) as e:
        _save(sections=_sections("ours"))
    assert e.value.status_code == 503 and e.value.extra["retry_after_s"] == 2
    assert reads == [1]  # the base read alone: no head read without the claim
    assert len(mem.rows) == 1


def test_claim_expiry_after_the_insert_was_sent_answers_outcome_unknown(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        await asyncio.sleep(1)

    monkeypatch.setattr(mem, "insert", slow)
    _claim(monkeypatch, block_s=0.05)
    with pytest.raises(BackendUnavailableError) as e:
        _save(sections=_sections("ours"))
    assert e.value.status_code == 503 and e.value.extra["outcome_unknown"] is True
    assert e.value.extra["operation"] == "session.brief_save"
    # A resend once an unanswered insert can no longer land reads the stored head.
    assert e.value.extra["retry_after_s"] == h.SAVE_CLAIM_TTL_S
    assert isinstance(e.value.__cause__, leases.ClaimExpired)


def test_an_insert_timeout_under_the_claim_answers_outcome_unknown(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def timed_out(table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        raise BackendTimeoutError("the insert ran past its bound", timeout_s=4.5)

    monkeypatch.setattr(mem, "insert", timed_out)
    _claim(monkeypatch)
    with pytest.raises(BackendUnavailableError) as e:
        _save(sections=_sections("ours"))
    assert e.value.extra["outcome_unknown"] is True
    assert isinstance(e.value.__cause__, BackendTimeoutError)


def test_claim_expiry_before_the_insert_answers_503_without_outcome_unknown(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _head_reads(mem, monkeypatch, slow_from=2)  # the head read under the claim
    _claim(monkeypatch, block_s=0.05)
    with pytest.raises(leases.ClaimExpired) as e:
        _save(sections=_sections("ours"))
    assert e.value.status_code == 503 and e.value.code == "BACKEND_UNAVAILABLE"
    assert e.value.extra["outcome_unknown"] is False
    assert mem.rows == []


def test_a_save_whose_insert_is_unanswered_keeps_the_claim_until_it_cannot_land(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper = Keeper(monkeypatch)
    reads = _head_reads(mem, monkeypatch)
    insert = mem.insert

    async def unanswered(table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        keeper.send("brief-insert")  # sent, and the server never answers it
        raise TimeoutError

    monkeypatch.setattr(mem, "insert", unanswered)
    with pytest.raises(BackendUnavailableError) as cut:
        _save(sections=_sections("ours"))
    assert cut.value.extra["outcome_unknown"] is True
    assert reads == [2]
    digest = hashlib.sha256(KEY.encode()).hexdigest()
    assert set(keeper.keys) == {f"session.brief/o/ns/{digest}"}

    monkeypatch.setattr(mem, "insert", insert)
    with pytest.raises(OverloadedError):
        _save(sections=_sections("next"))
    assert reads == [3]  # its base read only

    keeper.clock.advance(h.SAVE_CLAIM_TTL_S + 1)
    assert _save(sections=_sections("next")).revision == 1
    assert reads == [5] and keeper.keys == {}


def test_a_head_deleted_during_the_model_call_answers_409(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim(monkeypatch)
    _save(sections=_sections("base"))

    def delete() -> Awaitable[Any]:
        return h.handle_session_brief_delete(SessionBriefDeleteInput(**IDENT, brief_key=KEY))

    _claim(monkeypatch, meanwhile=delete)
    with pytest.raises(HTTPException) as e:
        _save(sections=_sections("ours"))
    assert e.value.status_code == 409 and e.value.detail["revision"] == 0
    got = asyncio.run(h.handle_session_brief_get(SessionBriefGetInput(**IDENT, brief_key=KEY)))
    assert not got.found and got.deleted and len(mem.rows) == 2


def test_a_head_deleted_and_created_again_during_the_model_call_answers_409(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim(monkeypatch)
    _save(sections=_sections("base").model_copy(update={"goal": "deleted goal"}))

    async def deleted_then_created() -> None:
        await h.handle_session_brief_delete(SessionBriefDeleteInput(**IDENT, brief_key=KEY))
        await h.handle_session_brief_save(_body(session_id="s2", sections=_sections("new")))

    _claim(monkeypatch, meanwhile=deleted_then_created)
    with pytest.raises(HTTPException) as e:
        _save(sections=_sections("ours"))
    assert e.value.status_code == 409 and e.value.detail["revision"] == 2
    stored = _stored(mem)
    assert [d.what for d in stored.decisions] == ["new decision"]
    assert [d.tried for d in stored.dead_ends] == ["new dead end"]
    assert [d.what for d in stored.done] == ["new done"]
    assert stored.goal == "" and len(mem.rows) == 3


def test_already_saved_is_checked_against_the_head(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = {
        "events": [E(kind="user", text="Move the ledger to Postgres.")],
        "event_cursor": "c9",
        "use_llm": False,
    }
    _claim(monkeypatch, meanwhile=_another_save(**window))
    out = _save(**window)
    assert not out.changed and out.reason == "already-saved" and out.revision == 1
    assert len(mem.rows) == 1


def test_the_revision_is_the_heads_plus_one_and_the_version_is_above_it(
    mem: _MemCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim(monkeypatch)
    _save(sections=_sections("base"))
    _claim(monkeypatch, meanwhile=_another_save(session_id="s2", sections=_sections("theirs")))
    assert _save(sections=_sections("ours")).revision == 3
    theirs, ours = mem.rows[-2:]
    assert ours["version"] > theirs["version"]

    # A brief written and deleted during the model call of a save that found none: the
    # save continues the revision count above the deletion and revives nothing.
    async def written_then_deleted() -> None:
        await h.handle_session_brief_save(_body(brief_key="work/b", sections=_sections("gone")))
        await h.handle_session_brief_delete(SessionBriefDeleteInput(**IDENT, brief_key="work/b"))

    _claim(monkeypatch, meanwhile=written_then_deleted)
    out = _save(brief_key="work/b", sections=_sections("ours"))
    assert out.revision == 2
    deleted, saved = mem.rows[-2:]
    assert deleted["tombstoned_at"] is not None and saved["tombstoned_at"] is None
    assert saved["version"] > deleted["version"]
    kept = sb_render.sections_from_json(saved["sections"])
    assert [d.what for d in kept.decisions] == ["ours decision"]
