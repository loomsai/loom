"""A repository's check state as a page of marks reads it.

A defect these fail on: a second page within the cache's minute that reads the state
rows again, an id no configured repository has that reads anything but `not_checked`
`unknown`, and one repository's pass detail that does not decode failing the read of
the others."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.code.domain.index.state import StateEntry
from server.knowledge.app import check_state
from server.knowledge.domain.anchor_check import CHECKED_MARK, PASS_KEY, PassDetail
from server.settings import settings

TRUNKS = {"r1": "billing", "r2": "ledger"}
GOOD = PassDetail(outcome="ok", anchored=True)


class _Reads:
    """The state rows and the reconcile cursor, counting the reads."""

    def __init__(self, details: dict[str, str]) -> None:
        self.details = details
        self.reads = 0

    async def index_states(
        self, pairs: Sequence[tuple[str, str]], keys: Sequence[str]
    ) -> dict[tuple[str, str], dict[str, StateEntry]]:
        self.reads += 1
        return {
            (org, cns): {
                "git_head": StateEntry(value="h2"),
                CHECKED_MARK: StateEntry(value="h2"),
                PASS_KEY: StateEntry(value="ok", detail=self.details[cns]),
            }
            for org, cns in pairs
        }

    async def cursor(self) -> dict[str, Any]:
        self.reads += 1
        return {"reconciled_at": "2026-11-02T09:00:00.000+00:00"}


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    found = _Reads({"billing": GOOD.to_json(), "ledger": GOOD.to_json()})
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    monkeypatch.setattr(
        check_state.code, "namespace_for_tags", lambda org, tags: TRUNKS.get(tags[0][5:], "")
    )
    monkeypatch.setattr(check_state.code, "index_states", found.index_states)

    class _Cursor:
        read = staticmethod(found.cursor)

    monkeypatch.setattr(check_state.anchor_reconcile, "reconcile_cursor", lambda org: _Cursor)
    return found


async def test_a_second_page_within_the_minute_reads_nothing(reads: _Reads) -> None:
    first = await check_state.check_states("acme", ["r1", "r2"])
    assert {rid: s.state for rid, s in first.items()} == {"r1": "checked", "r2": "checked"}
    assert reads.reads == 2
    again = await check_state.check_states("acme", ["r2", "r1"])
    assert (again, reads.reads) == (first, 2)


async def test_an_id_no_repository_has_reads_not_checked_unknown(reads: _Reads) -> None:
    (gone,) = (await check_state.check_states("acme", ["r9"])).values()
    assert (gone.state, gone.reason, gone.code_namespace) == ("not_checked", "unknown", "")


async def test_a_pass_detail_that_does_not_decode_reads_as_none(reads: _Reads) -> None:
    """The repository reads as one with no live anchor; the other's state still reads."""
    reads.details["ledger"] = "not json"
    states = await check_state.check_states("acme", ["r1", "r2"])
    assert (states["r1"].anchored, states["r2"].anchored) == (True, False)
    assert states["r2"].state == "checked"
