"""A saga can be registered and run detached — the caller gets
the erasure id at once, the saga checkpoints as usual, and a task nothing
else holds is kept referenced until it ends. `erasure.request` keeps its
inline shape and its admin gate. CH-free."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import server.erasure.app.handlers as handlers
import server.erasure.app.saga as h
from server.erasure.api.erasure import ErasureRequestInput


@pytest.fixture
def ledger(monkeypatch):
    rows: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []

    async def _insert(row):
        rows.append(dict(row))

    async def _emit(**kw):
        audits.append(kw)

    monkeypatch.setattr(h.erasure_ledger, "insert_request_checkpoint", _insert)
    monkeypatch.setattr(h.audit, "emit", _emit)
    return rows, audits


def _req(**over: Any) -> ErasureRequestInput:
    base: dict[str, Any] = {
        "org": "o",
        "scope_type": "namespace_list",
        "scope_value": '{"namespaces": ["code-widgets"], "external": false}',
        "requester": "alice@x",
        "external": False,
    }
    base.update(over)
    return ErasureRequestInput(**base)


@pytest.mark.asyncio
async def test_begin_registers_the_saga_and_keeps_the_flags_in_the_scope(ledger) -> None:
    rows, audits = ledger
    # the removed `purge` key of an older caller is dropped from the scope
    named = '{"namespaces": ["code-widgets"], "purge": true, "external": false}'
    inp, row, erasure_id, now = await h.begin_erasure(_req(scope_value=named))
    assert len(erasure_id) == 36 and row["id"] == erasure_id and row["attempts"] == 1
    assert rows and rows[0]["status"] == "in_progress" and rows[0]["steps_completed"] == []
    assert not inp.external and rows[0]["purge"] is True
    assert '"purge"' not in inp.scope_value and '"external": false' in inp.scope_value
    (a,) = audits
    assert a["event_type"] == "erasure.started" and a["request_id"] == erasure_id
    assert a["actor"] == "alice@x"


@pytest.mark.asyncio
async def test_detached_returns_at_once_and_runs_the_saga_in_the_background(
    ledger, monkeypatch
) -> None:
    ran: list[tuple[str, str, set[str]]] = []
    gate = asyncio.Event()

    async def _saga(*, input, row, erasure_id, requested_at, previously_completed):
        await gate.wait()
        ran.append((erasure_id, input.scope_type, set(previously_completed)))
        return "done"

    monkeypatch.setattr(h, "run_saga", _saga)
    erasure_id = await h.run_erasure_detached(_req())
    assert ran == []  # the caller did not wait
    assert any(t.get_name() == f"erasure-{erasure_id[:8]}" for t in h._DETACHED)
    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert ran == [(erasure_id, "namespace_list", set())]
    assert not any(t.get_name() == f"erasure-{erasure_id[:8]}" for t in h._DETACHED)


@pytest.mark.asyncio
async def test_a_detached_saga_that_raises_is_logged_not_lost(ledger, monkeypatch, caplog) -> None:
    async def _boom(**kw):
        raise RuntimeError("mutation refused")

    monkeypatch.setattr(h, "run_saga", _boom)
    erasure_id = await h.run_erasure_detached(_req())
    for _ in range(3):
        await asyncio.sleep(0)
    assert not any(t.get_name() == f"erasure-{erasure_id[:8]}" for t in h._DETACHED)
    assert any("detached saga ended with RuntimeError" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_erasure_request_still_runs_inline_through_begin(ledger, monkeypatch) -> None:
    seen: list[str] = []

    async def _saga(*, input, row, erasure_id, requested_at, previously_completed):
        seen.append(erasure_id)
        return SimpleNamespace(status="inline")

    monkeypatch.setattr(handlers, "run_saga", _saga)
    monkeypatch.setattr(handlers, "current_auth", lambda: None, raising=False)
    from server.auth.context import set_current_auth

    set_current_auth(None)  # auth-off: the admin gate is skipped, the saga runs inline
    out = await handlers.handle_erasure_request(_req())
    assert out.status == "inline" and out.ignored_args == [] and len(seen) == 1


@pytest.mark.parametrize(
    ("over", "ignored"),
    [
        ({}, []),
        ({"purge": False}, ["purge"]),
        ({"purge": True}, ["purge"]),
        # a namespace list's object carrying the removed key, as an older caller wrote it
        ({"scope_value": '{"namespaces": ["code-widgets"], "purge": true}'}, ["purge"]),
    ],
)
@pytest.mark.asyncio
async def test_a_request_naming_the_removed_purge_hears_it_in_ignored_args(
    ledger, monkeypatch, over: dict[str, Any], ignored: list[str]
) -> None:
    """Every erasure deletes its scope's rows: `purge` is accepted, unused and named."""
    from server.auth.context import set_current_auth
    from server.erasure.api.erasure import ErasureRequestOutput

    ran: list[str] = []

    async def _saga(*, input, row, erasure_id, requested_at, previously_completed):
        ran.append(input.scope_value)
        return ErasureRequestOutput(
            erasure_id=erasure_id, status="completed", steps=[], requested_at=requested_at
        )

    monkeypatch.setattr(handlers, "run_saga", _saga)
    set_current_auth(None)
    out = await handlers.handle_erasure_request(_req(**over))
    assert out.ignored_args == ignored and out.purge is True
    assert ran == ['{"namespaces": ["code-widgets"], "external": false}']


@pytest.mark.asyncio
async def test_a_request_answers_the_hold_fields_as_the_status_does(ledger, monkeypatch) -> None:
    """A completed erasure that left a document waiting on a legal hold says so in its own
    answer, from the reader `erasure.status` uses, read with sequential consistency after
    the saga wrote its hold rows. A hold read that fails leaves the fields out and notes
    it. Fails when the answer carries no hold field."""
    from server.auth.context import set_current_auth
    from server.core import ch
    from server.erasure.api.erasure import ErasureRequestOutput
    from server.observability import degradations

    async def _saga(*, input, row, erasure_id, requested_at, previously_completed):
        return ErasureRequestOutput(
            erasure_id=erasure_id, status="completed", steps=[], requested_at=requested_at
        )

    async def _gate(*_a):
        return None

    asked: list[tuple[str, list[tuple[str, str, str]], bool]] = []
    waiting = [{"hold_id": "H-1", "namespace": "team-x", "documents": 1, "turns": 0}]

    async def _fields(org, erasures):
        asked.append((org, list(erasures), ch.sequential_reads_active()))
        [(erasure_id, _, _)] = erasures
        return {
            erasure_id: handlers.hold_waits.HoldFields(
                held_skipped=1, waiting_on_holds=waiting, holds_partial=False
            )
        }

    monkeypatch.setattr(handlers, "run_saga", _saga)
    monkeypatch.setattr(handlers.hold_waits, "require_holds_rollout", _gate)
    monkeypatch.setattr(handlers.hold_waits, "hold_fields", _fields)
    set_current_auth(None)
    request = _req(scope_type="namespace", scope_value="team-x", external=True)
    out = await handlers.handle_erasure_request(request)
    body = out.model_dump(mode="json")
    assert (body["status"], body["held_skipped"], body["holds_partial"]) == ("completed", 1, False)
    assert body["waiting_on_holds"] == waiting
    assert asked == [("o", [(out.erasure_id, "namespace", "team-x")], True)]

    async def _unread(org, erasures):
        raise RuntimeError("holds down")

    monkeypatch.setattr(handlers.hold_waits, "hold_fields", _unread)
    degradations.begin()
    body = (await handlers.handle_erasure_request(request)).model_dump(mode="json")
    assert not set(body) & {"held_skipped", "waiting_on_holds", "holds_partial"}
    assert any("hold_fields_unread" in n for n in degradations.current())
