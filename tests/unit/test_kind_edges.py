"""The structural edges a record op writes (`server.memory.app.kind_edges`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.memory.app import kind_edges, ops

DECLARED = datetime(2026, 3, 1, 12, 0, 0, 250)


async def test_an_edge_written_again_keeps_its_declaration(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when a record op written again declares its live edges at its write time: like
    # a re-link through memory.link, only the write time moves. An edge stored without a
    # declaration keeps none; an edge of another relation is a new one.
    written: list[dict[str, Any]] = []

    async def link_edge(*rows: dict[str, Any]) -> None:
        written.extend(rows)

    monkeypatch.setattr(ops, "link_edge", link_edge)
    live = {
        ("up/a", "depends_on"): {"declared_at": DECLARED},
        ("up/b", "depends_on"): {"declared_at": None},
        ("up/c", "derived_from"): {"declared_at": DECLARED},
    }
    failed = await kind_edges.link_structural(
        "o",
        "n",
        "decisions/db",
        ["up/a", "up/b", "up/c", "up/d"],
        "depends_on",
        op="decision.record",
        explanation=lambda to_key: f"rests on {to_key}",
        evidence=["decision.record"],
        confidence=1.0,
        run_id="-",
        live=live,
    )
    assert failed == {}
    declared = {r["to_key"]: r["declared_at"] for r in written}
    assert declared == {
        "up/a": DECLARED,
        "up/b": None,
        "up/c": written[2]["created_at"],
        "up/d": written[3]["created_at"],
    }
