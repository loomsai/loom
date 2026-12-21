"""What an unfinished speaker saga fences: the documents of its own namespaces, read
through every ledger statement as its fence form (`ledger_sql.FENCE_SCOPE_VALUE`), never
the stored scope with its selections; an unreadable one fences every namespace.

A defect these fail on: a fence read that selects the stored scope (megabytes of
selections per row), a reader that lets a document of a saga's namespace through, a
reader that fences a namespace the saga does not name, and an unreadable value let
through.
"""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.app import ledger_reads
from server.erasure.domain import ledger_sql
from server.erasure.store import ledger, pg_ledger
from server.knowledge.app import move, past_time, restore
from server.memory.store import past_time as memory_past_time
from tests.unit import speaker_world as sw

FENCE = '{"v":"speaker:fence","namespaces":["eng"],"decisions_reach":"org"}'


def test_every_fence_statement_reads_the_fence_form() -> None:
    for fn in (ledger.unfinished_since, ledger.unfinished_reaching):
        assert "{FENCE_SCOPE_VALUE} AS scope_value" in inspect.getsource(fn), fn.__name__
    assert ledger_sql.FENCE_SCOPE_VALUE in memory_past_time._LEDGER_LEG_SQL
    assert inspect.getsource(pg_ledger).count("{PG_FENCE_SCOPE_VALUE} AS scope_value") == 2


def test_the_fence_form_of_a_large_scope_carries_no_selection() -> None:
    req = sw.request(
        namespaces=[f"ns{i}" for i in range(500)],
        selection={f"ns{i}": {f"zoom://m{i}": ["Ana Ruiz"]} for i in range(500)},
    )
    parsed = json.loads(sw.stored(req, reach="org"))
    # What the SQL concatenates: the raw namespaces and reach of the stored scope.
    fence = (
        '{"v":"speaker:fence","namespaces":'
        + json.dumps(parsed["namespaces"], separators=(",", ":"))
        + ',"decisions_reach":"org"}'
    )
    assert not {"selection", "narrowed", "preview_turns", "identifiers"} & set(json.loads(fence))
    assert len(fence) < len(json.dumps(parsed)) / 3


@pytest.fixture
def fences(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = [{"scope_type": "speaker", "scope_value": FENCE}]

    async def unfinished_reaching(*a: Any, **kw: Any) -> list[dict[str, str]]:
        return rows

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", unfinished_reaching)
    return rows


async def test_a_document_read_is_fenced_in_the_sagas_namespaces_only(
    fences: list[dict[str, str]],
) -> None:
    oldest = datetime(2026, 10, 1, tzinfo=UTC)
    assert await past_time._fenced(sw.ORG, "eng", "-", oldest)
    assert not await past_time._fenced(sw.ORG, "sales", "-", oldest)
    fences[0]["scope_value"] = "{not json"
    assert await past_time._fenced(sw.ORG, "sales", "-", oldest)


async def test_a_restore_and_a_move_ask_the_same_question(fences: list[dict[str, str]]) -> None:
    doc = sw.meeting("zoom://acme/m1", [("Ben Ode", sw.DEMO)]).row
    assert await restore._ledger_covering(doc, signed=False) == fences
    other = doc.model_copy(update={"namespace": "sales"})
    assert await restore._ledger_covering(other, signed=False) == []
    # A move out of `sales` is fenced when it goes into the saga's namespace.
    assert await move._erasing(other, 0, "eng", 0)
    assert not await move._erasing(other, 0, "support", 0)


@pytest.mark.asyncio
async def test_a_move_into_a_namespace_no_entry_names_reads_no_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move's target suppression reads the holds only when an entry could apply: the
    namespace without entries stays free of a hold read (and of its failure)."""
    from types import SimpleNamespace

    from server.knowledge.app import legal_holds, move, suppression

    async def no_entries(org: str, ns: str) -> suppression.Suppressor:
        return suppression.Suppressor.of(org, [])

    async def held_set(*a: object, **k: object) -> None:
        raise AssertionError("no hold is read for a namespace without entries")

    monkeypatch.setattr(suppression, "suppressor", no_entries)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    doc = SimpleNamespace(org="o", metadata=json.dumps({"ingested_format": "transcript"}))
    # As the move reads it: the target's suppressor, then its suppression of the document.
    suppress = await move._target_suppressor(doc, "eng")  # type: ignore[arg-type]
    assert suppress is not None
    assert await move._target_suppression(doc, "eng", suppress, None) is None  # type: ignore[arg-type]
