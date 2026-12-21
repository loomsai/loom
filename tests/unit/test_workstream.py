"""The workstream a memory's tags name (server/memory/domain/workstream.py)."""

from __future__ import annotations

from server.memory.domain.workstream import workstream_of


def test_first_work_tag() -> None:
    assert workstream_of(["repo:acme/app", "work:ledger-move", "work:other"]) == "ledger-move"


def test_no_work_tag() -> None:
    assert workstream_of(["repo:acme/app", "workstream", "branch:main"]) == ""
