"""Stewardship state is about attention, never about truth: nothing that serves, ranks,
expires, pins or authorizes reads it. A source scan holds that."""

from __future__ import annotations

import re
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"

# The modules that name the table: its repository and the handlers that call it, and
# the erasure steps and census row that cover it.
_NAMES_THE_TABLE = {
    "memory/store/stewardship.py",
    "memory/app/stewardship.py",
    "erasure/store/census.py",
    "erasure/store/steps_ledgers.py",
}
# The modules that import a stewardship module: the group's own, the registry that
# lists its ops, the reminder, which counts the items that wait and writes a task,
# `curator.status`, which reports the same counts to a namespace admin, the
# worklist, which lists the items whose review waits for a person and serves no
# content, and the schema-check handler and its rules, which read a target's head
# through the head readers (the rules name the `Head` type alone) and never a
# stewardship state, and knowledge.list, whose `mine` filter and steward columns read
# who should act, never a state.
_IMPORTS_STEWARDSHIP = {
    "knowledge/app/list_living.py",
    "knowledge/app/schema_checks.py",
    "knowledge/domain/schema_checks.py",
    "memory/api/models_stewardship.py",
    "memory/api/ops_stewardship.py",
    "memory/app/curator_status.py",
    "memory/app/reminders.py",
    "memory/app/stewardship.py",
    "memory/app/worklist.py",
    "memory/domain/reminders.py",
    "operations/registry.py",
}
_IMPORT = re.compile(
    r"^\s*(?:from|import)\s+server\.memory\.(?:api|app|domain|store)\b[^\n]*stewardship\b",
    re.MULTILINE,
)


def test_only_the_stewardship_modules_and_erasure_name_the_table() -> None:
    """A read path, ranker, sweep, pin path or gate that named the table, or imported
    the modules that derive a state, could act on `overdue`; none does."""
    modules = {str(p.relative_to(SERVER)): p.read_text() for p in SERVER.rglob("*.py")}
    assert {m for m, text in modules.items() if "stewardship_events" in text} == _NAMES_THE_TABLE
    assert {m for m, text in modules.items() if _IMPORT.search(text)} == _IMPORTS_STEWARDSHIP
    assert not [m for m, text in modules.items() if m.startswith("auth/") and "steward" in text]
