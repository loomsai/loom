"""A user erasure blanks the user as a source removal's requester and as the admin who
wrote, confirmed or removed a source's rules and changes, in place, and fails while a row
still names them."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.erasure.store import census
from server.erasure.store import steps_ledgers as ledger_steps
from server.knowledge.domain.removal_request import requester_of

_TABLES = ("loom.knowledge_source_rules", "loom.knowledge_source_changes")


class _CH:
    """`counts` answers each count in turn; a system.mutations poll finds the update done."""

    def __init__(self, counts: list[int]) -> None:
        self.counts = list(counts)
        self.counted: list[str] = []
        self.updates: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, int]:
        self.counted.append(" ".join(sql.split()))
        return {"n": self.counts.pop(0)}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "system.mutations" in sql
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.updates.append((" ".join(sql.split()), dict(params or {})))


def test_every_spelling_a_requester_or_admin_takes_is_a_form_the_step_matches() -> None:
    # Fails when a requester stored as the server stores it escapes the step.
    forms = ledger_steps.requester_forms(["Ada@Example.com", "u-1"])
    for stored in (
        requester_of("ADA@example.com", ""),
        requester_of("", "human:Ada@Example.com"),
        requester_of("user:U-1", ""),
        requester_of("process:ada@example.com", ""),
    ):
        assert stored in forms, stored
    assert forms == sorted(forms) and forms == [f.casefold() for f in forms]


def test_the_step_blanks_the_requester_and_erases_the_admin_in_both_tables() -> None:
    ch = _CH([2, 1, 0, 0])
    n = asyncio.run(ledger_steps.blank_source_requester_by_user("acme", ["u-1"], ch=ch))
    assert n == 3
    assert [u.split()[2] for u, _ in ch.updates] == list(_TABLES)
    rules, changes = (u for u, _ in ch.updates)
    assert "requester = if(requester IN {forms:Array(String)}, '', requester)" in rules
    assert "created_by = if(lowerUTF8(created_by) IN" in rules and "removed_by" in rules
    assert "confirmed_by = if(lowerUTF8(confirmed_by) IN" in changes
    # Every version is rewritten, and the step counts both tables again itself, since
    # the census does not count them.
    assert all(" FINAL " not in c for c in ch.counted)
    assert [c.split(" FROM ")[1].split()[0] for c in ch.counted[2:]] == list(_TABLES)
    assert ch.updates[0][1]["forms"] == ledger_steps.requester_forms(["u-1"])


def test_a_row_still_naming_the_user_fails_the_step_so_the_saga_runs_it_again() -> None:
    ch = _CH([1, 0, 0, 1])
    with pytest.raises(RuntimeError, match="knowledge_source_changes: 1 row"):
        asyncio.run(ledger_steps.blank_source_requester_by_user("acme", ["u-1"], ch=ch))


def test_the_census_names_the_step_that_owns_both_tables() -> None:
    assert census.STEP_ONLY_TABLES["source_rules.blank_requester"] == _TABLES
