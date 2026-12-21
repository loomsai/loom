"""The ClickHouse authority sends the retirement queue's and the exclusion lists' statements
it sent before they had a Postgres twin, byte for byte, and opens no Postgres pool: every
function of `server/knowledge/store/source_retirements.py` and `source_exclusions.py` that
branches on `pg.enabled()` runs against a recorder, and what it sent is compared with
`fixtures/knowledge_source_lists_ch_statements.json`.

Regenerate the golden file with
`python -m tests.unit.test_knowledge_source_lists_ch_path --capture` only when a ClickHouse
statement of these functions changes on purpose."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.store import source_retirements
from server.knowledge.store.source_exclusions import read as read_lists
from server.knowledge.store.source_exclusions import write as write_list

# Imported before the unit suite's stand-in replaces the module's function for every read
# of copy stamps (`_no_assigned_sources`).
from server.knowledge.store.source_retirements import switched_in
from tests.unit import test_knowledge_sources_ch_path as ch_path
from tests.unit.ch_fake import RecordingCH

GOLDEN = Path(__file__).parent / "fixtures" / "knowledge_source_lists_ch_statements.json"
ORG, NS = ch_path.ORG, ch_path.NS
MIRROR = "acl-" + "0" * 24
ENTRY = source_retirements.Retirement(
    ORG,
    NS,
    "docs",
    "00000000-0000-4000-8000-000000000001",
    "gdrive",
    MIRROR,
    queued_at="2026-01-02T03:04:05+00:00",
)

CALLS: dict[str, Callable[[RecordingCH], Awaitable[Any]]] = {
    "retirement_queue": lambda ch: source_retirements.write(ENTRY, pending=True, ch=ch),
    "retirement_finish": lambda ch: source_retirements.write(ENTRY, pending=False, ch=ch),
    "retirement_page": lambda ch: source_retirements.page((ENTRY.key, "0" * 64), ch=ch),
    "retirement_page_start": lambda ch: source_retirements.page(("", ""), ch=ch),
    "retirement_pending": lambda ch: source_retirements.pending(ENTRY, ch=ch),
    "retirements_switched_in": lambda ch: switched_in(ORG, [NS, "wiki"], limit=5, ch=ch),
    # Imported before the unit suite's in-memory lists replace the module's functions.
    "exclusions_read": lambda ch: read_lists(ORG, NS, ["docs", "wiki"], ch=ch),
    "exclusions_read_none": lambda ch: read_lists(ORG, NS, [], ch=ch),
    "exclusions_write": lambda ch: write_list(
        ORG, NS, "docs", source_id=ENTRY.source_id, detail="[]", ch=ch
    ),
    "exclusions_drop": lambda ch: write_list(ORG, NS, "docs", source_id="", detail="", ch=ch),
}


def _recorded() -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for label, call in CALLS.items():
        ch = RecordingCH(strict=False)
        asyncio.run(call(ch))
        out[label] = json.loads(json.dumps(ch_path._sent(ch), default=str))
    return out


def test_each_function_sends_the_recorded_statements_and_no_postgres_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch_path._clickhouse_alone(monkeypatch)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    recorded = _recorded()
    assert recorded.keys() == golden.keys()
    for label, sent in recorded.items():
        assert sent == golden[label], label


def _capture() -> None:
    with pytest.MonkeyPatch.context() as mp:
        ch_path._clickhouse_alone(mp)
        GOLDEN.write_text(json.dumps(_recorded(), indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if "--capture" in sys.argv:
        _capture()
